# JAD integration

The three add-on repositories extend [JAD](https://github.com/eclipse-dataspace-hub/jad); they do not replace its connector, provisioning, or identity services.

| Repository | What it provides |
| --- | --- |
| `jad` | Installs Core Platform Distribution (EDC-V, Identity Hub, Issuer Service, CFM, jwtlet, Siglet and the Traefik gateway), then `charts/jad-dataspace-profile` for JAD seeds, Redline and the certificate-exchange dataplane. The optional `/ui` portal is not `jad-ui`. |
| `jad-ui` | Angular dashboard using EDC Dashboard Core. Operators register/deploy tenants and manage dataspaces; tenant admins manage memberships, partners, policies and contracts; tenant users use Files and Explore. The `ops/` Helm chart deploys the dashboard, Keycloak, its sync agent, the JAD policy/CEL seed job, and both app charts below. |
| [`edc-administration-api-client`](https://github.com/eclipse-dataspace-hub/edc-administration-api-client) | Spring Boot proxy from Keycloak-authenticated browser calls to EDC APIs and the Siglet token API. Exchanges its **own Kubernetes service-account token** at jwtlet, using the browser token's `participant_context_id` as the resource. Both tenant roles share the same participant-scoped backend permissions. |
| [`file-sharing-app`](https://github.com/eclipse-dataspace-hub/file-sharing-app) | Spring Boot file service backed by MongoDB/GridFS. `/api/files` uses Keycloak and checks the owner context; `/api/dataplane/files` uses a Siglet transfer token. File bytes do not pass through the administration proxy or EDC control plane. |

## Components

```mermaid
flowchart LR
    People[Operator / tenant admin / tenant user] --> UI

    subgraph Addons[Add-on repositories]
        UI["jad-ui: Angular + EDC Dashboard Core"]
        KC[Keycloak: jad-dev]
        Agent[keycloakagent]
        Proxy[EDC Administration API proxy]
        Files[File Sharing App]
        Mongo[(MongoDB / GridFS)]
        Files --> Mongo
    end

    subgraph Base[JAD base]
        Redline[Redline]
        subgraph Core[Core Platform Distribution]
            CFM[CFM managers and agents]
            EDC[EDC-V control plane]
            Identity[Identity Hub / Issuer Service]
            Jwtlet[jwtlet]
            Siglet[Siglet]
        end
        Redline -->|provision and read status| CFM
        CFM -->|provision participant contexts and credentials| EDC & Identity
        EDC -->|transfer signaling| Siglet
    end

    UI -->|OIDC sign-in| KC
    UI -->|tenants, memberships, partners| Redline
    UI -->|management and transfer-token requests| Proxy
    UI -->|file API and HTTP-pull download| Files
    Agent -->|poll participants| Redline
    Agent -->|sync users and claims| KC
    Agent -->|reconcile proxy mappings| Jwtlet
    Agent -->|register Siglet per participant| EDC
    Proxy -->|exchange service-account token| Jwtlet
    Proxy -->|GlassAPI via Traefik / Clearglass| EDC & Identity
    Proxy -->|transfer-token API| Siglet
    Files -.->|download-token verification keys| Siglet
```

## Register, deploy and enable sign-in

Registration creates a Redline tenant and participant record under service provider `1`, with `dataspaceInfos: []`. The operator deploys separately. CFM uses NATS internally; [keycloakagent](../ops/keycloakagent/agent.py) **polls Redline** and creates the two tenant accounts in Keycloak once it can resolve the participant's DID and DSP endpoint. The registration form does not ask for a password, and the UI does not display or email login credentials.

### Development logins

For tenant accounts, the agent takes the last colon-separated segment of the deployed participant DID as `<slug>`. For example, `did:web:identity.jad.localhost:demo-provider` gives `demo-provider`. When an operator deploys from the UI, that segment normally comes from the slugified tenant name. The operator account is seeded separately by the [Keycloak realm import](../ops/templates/keycloak/configmap-realm.yaml); it is not derived from a tenant DID.

| Role | Username | Initial password |
| --- | --- | --- |
| `tenant-user` | `<slug>` (e.g. `demo-provider`) | Same as the username |
| `tenant-admin` | `<slug>-admin` (e.g. `demo-provider-admin`) | `admin` |
| `operator` | `operator` | `operator` |

Sign in on the Keycloak page in the `jad-dev` realm, not with the Keycloak server administrator account. The agent sets tenant passwords only when it creates the accounts; later syncs update roles and attributes without resetting passwords. These predictable defaults are for local development only. Replace them before exposing the deployment to other users.

### Onboarding sequence

```mermaid
sequenceDiagram
    actor R as Registrant
    actor O as Operator
    participant UI as JAD UI
    participant RL as Redline
    participant CFM
    participant EDC as EDC-V / Identity Hub / Issuer
    participant A as keycloakagent
    participant J as jwtlet
    participant KC as Keycloak

    R->>UI: Submit /register (or operator registers tenant)
    UI->>RL: Register tenant without membership
    O->>UI: Deploy participant from Open Registrations
    UI->>RL: Deploy participant with generated did:web ID
    RL->>CFM: Create CFM tenant if needed and deploy participant profile
    CFM-->>RL: Return profile and initial agent states
    CFM->>EDC: Provision participant resources asynchronously
    loop Until agent states are terminal or polling times out
        UI->>RL: Read participant status
        RL->>CFM: Read participant profile
        RL-->>UI: Updated agent states
    end
    loop Every 60 seconds
        A->>RL: List participants under service provider 1
        loop For each resolvable participant
            A->>EDC: Read DID document via Identity Hub for DSP URL and context ID
            A->>J: Upsert proxy mapping and exchange agent token for management
            A->>EDC: Register or update Siglet HTTP-pull dataplane
            A->>KC: Create/update tenant-admin and tenant-user accounts and claims
        end
    end
```

## Tenant admin: membership, partners and publishing setup

Membership is local Redline metadata: joining or leaving does not provision connector resources or issue/revoke credentials. Partners belong to a specific participant membership. Redline has no standalone partner-delete API; leaving removes that membership's references.

```mermaid
sequenceDiagram
    actor A as Tenant admin
    participant UI as JAD UI
    participant KC as Keycloak
    participant RL as Redline
    participant P as EDC proxy
    participant EDC as Participant control plane

    A->>UI: Sign in
    UI->>KC: OIDC authorization code + PKCE
    KC-->>UI: Tokens with role, participant_context_id and edc_connector_config
    A->>UI: Join, edit or leave a dataspace
    UI->>RL: Resolve current tenant by DID and write membership metadata
    A->>UI: Add a registered or external partner to a joined dataspace
    UI->>RL: Save partner reference on that membership
    A->>UI: Define access and contract policies and a contract definition
    UI->>P: Submit policies and contract definition using Keycloak token
    P->>EDC: Forward management calls using jwtlet token
```

## Tenant user: discover and negotiate

Tenant users sign in through the same Keycloak flow. Both views load owned files and remote catalogs. Explore shows only remote datasets; Files shows owned files plus remote datasets with an agreement. Public DID requests carry no Keycloak token.

```mermaid
sequenceDiagram
    actor U as Tenant user
    participant UI as JAD UI
    participant RL as Redline
    participant DID as Partner DID host
    participant P as EDC proxy
    participant J as jwtlet
    participant C as Consumer control plane
    participant V as Provider control plane

    U->>UI: Open Explore
    UI->>RL: Read joined dataspaces and their partner references
    UI->>UI: Deduplicate partners by DID
    loop For each unique partner
        UI->>DID: Resolve public ProtocolEndpoint
        UI->>P: Request partner catalog with Keycloak bearer
        P->>P: Validate Keycloak JWT and read participant context
        P->>J: Exchange proxy service-account token for that context
        J-->>P: Scoped jwtlet token
        P->>C: Request catalog with jwtlet bearer
        C->>V: DSP catalog request
        V-->>C: Provider catalog
        C-->>P: Catalog response
        P-->>UI: Catalog response
    end
    UI->>P: Query contract agreements
    UI->>UI: Match agreements to datasets by asset ID
    U->>UI: Request access to a dataset
    UI->>P: Initiate negotiation using catalog offer
    P->>C: Forward management request (same token exchange)
    C->>V: Negotiate over DSP
    loop Until FINALIZED or timeout
        UI->>P: Poll negotiation state via proxy
    end
    UI->>P: Refresh agreements after finalization
```

## Tenant user: upload and publish a file

```mermaid
sequenceDiagram
    actor U as Tenant user
    participant UI as JAD UI
    participant F as File Sharing App
    participant DB as MongoDB / GridFS
    participant EDC as Control plane via EDC proxy

    U->>UI: Select file and existing admin-authored contract definition
    UI->>EDC: Verify contract definition exists
    UI->>F: POST /api/files/{ownerContext} with file, metadata and Keycloak bearer
    F->>DB: Store file bytes and context-scoped metadata
    UI->>F: List owned files and locate the upload by its marker
    F-->>UI: Stored file ID
    UI->>EDC: Create asset with fileId and owner participantContextId in dataplane metadata
    UI->>EDC: Re-read definition and append asset ID criterion, preserving policy IDs
    UI-->>U: Refresh Files
```

The upload creates neither a policy nor a contract definition.
## Tenant user: download a remote file

```mermaid
sequenceDiagram
    actor U as Tenant user
    participant UI as JAD UI
    participant P as EDC proxy
    participant C as Consumer control plane
    participant V as Provider control plane
    participant S as Siglet
    participant F as Provider File Sharing App

    U->>UI: Download remote file with an agreement
    UI->>P: Initiate transfer with agreement ID and Siglet HTTP-pull profile
    P->>C: Forward using participant-scoped jwtlet token
    C->>V: Request transfer over DSP
    Note over C,S: Registered Siglet dataplanes handle signaling for consumer and provider
    V->>S: Start provider data flow
    S-->>V: Provider endpoint and transfer token
    V-->>C: DSP transfer start
    loop Until STARTED, termination or timeout
        UI->>P: Poll transfer state via proxy
    end
    UI->>P: GET /proxy/siglet/tokens/{consumerContext}/{transferId} with Keycloak bearer
    P->>S: Fetch consumer's EDR using jwtlet token with siglet-token-api scope
    S-->>UI: Endpoint and transfer token via proxy
    UI->>F: GET returned endpoint with Siglet transfer token
    F-->>UI: File bytes for token's provider context and file ID
    UI-->>U: Browser download
```


