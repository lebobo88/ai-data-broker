# 05 — Source Connector API & Auth Reference

**Stream:** Integration Specialist Research  
**Date:** 2026-06-30  
**Purpose:** Concrete API + auth specifics for the four source systems that the Data Broker's connector layer will abstract. Connectors will be mocked behind real interfaces; mocks must mirror actual API response shapes.

---

## Table of Contents

1. [Salesforce](#1-salesforce)
2. [Genesys Cloud](#2-genesys-cloud)
3. [Jira (Atlassian Cloud)](#3-jira-atlassian-cloud)
4. [Microsoft 365 / Graph](#4-microsoft-365--graph)
5. [Canonical Entity Mapping](#5-canonical-entity-mapping)
6. [Connector Interface Design](#6-connector-interface-design)
7. [Sources](#7-sources)

---

## 1. Salesforce

### 1.1 Summary Table

| Dimension | Detail |
|-----------|--------|
| **Auth** | OAuth2 JWT Bearer Flow (server-to-server, certificate-based, no user prompt, no refresh token). Also supports Connected App client_credentials. Token endpoint: `POST https://{instance}.my.salesforce.com/services/oauth2/token`. |
| **API Version** | v66.0 (Spring '26, current as of June 2026). Versioned path: `/services/data/v66.0/`. |
| **Base URL** | `https://{myDomain}.my.salesforce.com/services/data/v66.0/` |
| **Core read endpoints** | `GET /sobjects/{Object}/{Id}` · `GET /query?q=<SOQL>` · `GET /queryAll?q=<SOQL>` (includes deleted) · `GET /sobjects/{Object}/describe` |
| **Core write endpoints** | `POST /sobjects/{Object}` (create) · `PATCH /sobjects/{Object}/{Id}` (update) · `DELETE /sobjects/{Object}/{Id}` |
| **Bulk 2.0** | `POST /jobs/ingest` → `PUT /jobs/ingest/{jobId}/batches` → `PATCH /jobs/ingest/{jobId}` (close). Processes in 10K-record chunks asynchronously. Max 150M records/job. |
| **Pagination** | SOQL response includes `nextRecordsUrl` (cursor). Default page: 2,000 records. `queryMore` pattern via the cursor URL. |
| **Rate limits** | **Daily pool (org-wide):** 100K + (1K/license on Enterprise; 5K/license on Unlimited). Shared across REST, SOAP, Bulk, Connect. **Concurrent:** 25 long-running requests (>20s) per org; Developer orgs: 5. **Bulk 2.0:** 15K batches/24h. **Timeout:** 10 min per call. Header: `X-Salesforce-Limit-Info: api-usage=N/M`. |
| **Change events** | **Pub/Sub API** (gRPC + Apache Avro, HTTP/2). Endpoint: `api.pubsub.salesforce.com:7443`. Subscribe RPC streams events. **CDC channel format:** `/data/{Object}ChangeEvent` (single object) or `/data/ChangeEvents` (all selected objects). **Platform Events channel:** `/event/{EventName}__e`. **Delivery allocation:** 50K events/day on standard tiers; add-on license for higher volumes. |

### 1.2 Core Object Shapes (key fields for mock fidelity)

**Account**
```json
{
  "Id": "001xxxxxxxxxxxx",
  "Name": "Acme Corp",
  "Type": "Customer",
  "Industry": "Technology",
  "BillingCity": "San Francisco",
  "BillingCountry": "US",
  "OwnerId": "005xxxxxxxxxxxx",
  "CreatedDate": "2024-01-15T10:00:00.000Z",
  "LastModifiedDate": "2026-06-01T08:30:00.000Z"
}
```

**Contact**
```json
{
  "Id": "003xxxxxxxxxxxx",
  "FirstName": "Jane",
  "LastName": "Smith",
  "Email": "jane.smith@acme.com",
  "Phone": "+14155551234",
  "AccountId": "001xxxxxxxxxxxx",
  "Title": "CTO",
  "Department": "Engineering",
  "LastModifiedDate": "2026-05-20T12:00:00.000Z"
}
```

**Lead**
```json
{
  "Id": "00Qxxxxxxxxxxxx",
  "FirstName": "Bob",
  "LastName": "Jones",
  "Email": "bob@prospect.io",
  "Company": "Prospect Inc",
  "Status": "Working",
  "LeadSource": "Web",
  "IsConverted": false
}
```

**Opportunity**
```json
{
  "Id": "006xxxxxxxxxxxx",
  "Name": "Acme - Enterprise Deal",
  "Amount": 250000.00,
  "CloseDate": "2026-09-30",
  "StageName": "Negotiation/Review",
  "AccountId": "001xxxxxxxxxxxx",
  "Probability": 70
}
```

**Case**
```json
{
  "Id": "500xxxxxxxxxxxx",
  "Subject": "Login issue",
  "Status": "Open",
  "Priority": "High",
  "Origin": "Web",
  "AccountId": "001xxxxxxxxxxxx",
  "ContactId": "003xxxxxxxxxxxx",
  "CreatedDate": "2026-06-28T09:00:00.000Z"
}
```

### 1.3 CDC / Pub-Sub API Event Shape (Avro-decoded example)

```json
{
  "ChangeEventHeader": {
    "entityName": "Contact",
    "recordIds": ["003xxxxxxxxxxxx"],
    "changeType": "UPDATE",
    "changedFields": ["Email", "Phone"],
    "changeOrigin": "com/salesforce/api/rest/66.0",
    "transactionKey": "000abc123",
    "commitTimestamp": 1750000000000
  },
  "Email": "jane.new@acme.com",
  "Phone": "+14155559999"
}
```

### 1.4 Auth Flow (JWT Bearer)

```
1. Generate self-signed X.509 certificate; upload public key to Connected App.
2. Build JWT: { iss: client_id, sub: username, aud: "https://login.salesforce.com", exp: now+180 }
3. Sign with private key (RS256).
4. POST https://{instance}.my.salesforce.com/services/oauth2/token
   Body: grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion={signedJwt}
5. Response: { "access_token": "...", "instance_url": "https://..." }
6. Use: Authorization: Bearer {access_token}
```

---

## 2. Genesys Cloud

### 2.1 Summary Table

| Dimension | Detail |
|-----------|--------|
| **Auth** | OAuth2 Client Credentials. Token endpoint: `POST https://login.{region}.mypurecloud.com/oauth/token`. HTTP Basic with `client_id:client_secret`, body `grant_type=client_credentials`. Token lifetime: 1 hour; must refresh proactively. Also supports Authorization Code + PKCE for user-context apps. |
| **API Version** | v2 (stable). |
| **Base URL** | `https://api.{region}.mypurecloud.com/api/v2` — region examples: `usw2`, `cac1`, `euw1`, `aps1`, `apne1`. |
| **Core read endpoints** | `GET /users` · `GET /users/{userId}` · `GET /conversations` (active) · `GET /conversations/{conversationId}` · `GET /externalcontacts/contacts` · `GET /routing/queues` |
| **Analytics endpoints** | `POST /analytics/conversations/aggregates/query` (sync) · `POST /analytics/conversations/details/jobs` (async) → `GET /analytics/conversations/details/jobs/{jobId}` (poll) → `GET /analytics/conversations/details/jobs/{jobId}/results` |
| **Core write endpoints** | `POST /externalcontacts/contacts` · `PATCH /externalcontacts/contacts/{contactId}` · `POST /routing/queues` |
| **Pagination** | Query params: `pageSize` (default 25, max 100) + `pageNumber` (1-based). Response envelope: `{ "entities": [...], "pageSize": N, "pageNumber": N, "pageCount": N, "total": N }` |
| **Rate limits** | HTTP 429 on breach. Response headers: `RateLimit-Limit`, `RateLimit-Remaining`, `RateLimit-Reset`, `Retry-After`. Default: ~300 req/min per OAuth client. Cannot be bypassed by using multiple clients — limits apply per-org. Implement exponential backoff. |
| **Change events** | **Notification Channels API (WebSocket)**. `POST /notifications/channels` → returns `{ "id": "channelId", "connectUri": "wss://..." }`. Subscribe to topics: `POST /notifications/channels/{channelId}/subscriptions` with `[{ "id": "v2.users.{userId}.conversations" }]`. Key topics: `v2.conversations.{conversationId}`, `v2.users.{userId}.conversations`, `v2.routing.queues.{queueId}.users`, `v2.externalcontacts.contact.{contactId}`. Messages are JSON over WebSocket. Channel has heartbeat/timeout; must reconnect on disconnect. |

### 2.2 Core Object Shapes

**User**
```json
{
  "id": "a3bc1234-0000-1111-aaaa-000000000001",
  "name": "Alice Agent",
  "email": "alice@company.com",
  "department": "Customer Support",
  "division": { "id": "div-id", "name": "North America" },
  "acdAutoAnswer": true,
  "state": "active",
  "dateModified": "2026-06-01T10:00:00.000Z"
}
```

**Conversation**
```json
{
  "id": "conv-0000-1111-2222-333333333333",
  "startTime": "2026-06-30T14:00:00.000Z",
  "endTime": "2026-06-30T14:22:15.000Z",
  "participants": [
    {
      "id": "part-id",
      "purpose": "agent",
      "userId": "a3bc1234-...",
      "queueId": "queue-id",
      "mediaType": "call"
    }
  ],
  "conversationChannels": ["call"],
  "state": "disconnected"
}
```

**ExternalContact**
```json
{
  "id": "ext-contact-id",
  "firstName": "Bob",
  "lastName": "Customer",
  "phones": [{ "extension": "1234", "number": "+14155550001", "phoneType": "WORK" }],
  "emails": [{ "address": "bob@customer.com", "type": "WORK" }],
  "organization": { "id": "org-id", "name": "Customer Corp" }
}
```

**Queue**
```json
{
  "id": "queue-id",
  "name": "Tier-1 Support",
  "division": { "id": "div-id" },
  "mediaSettings": { "call": { "alertingTimeoutSeconds": 30 } },
  "memberCount": 12
}
```

### 2.3 Notification Channel WebSocket Flow

```
1. POST /api/v2/notifications/channels
   → { "id": "ch-xxx", "connectUri": "wss://streaming.{region}.mypurecloud.com/channels/ch-xxx" }

2. Open WebSocket to connectUri.

3. POST /api/v2/notifications/channels/ch-xxx/subscriptions
   Body: [{ "id": "v2.users.{myUserId}.conversations" }]

4. Receive JSON messages:
   { "topicName": "v2.users.{userId}.conversations",
     "eventBody": { "id": "conv-id", "participants": [...] },
     "metadata": { "CorrelationId": "..." } }

5. Send periodic heartbeat or reconnect after idle timeout.
```

---

## 3. Jira (Atlassian Cloud)

### 3.1 Summary Table

| Dimension | Detail |
|-----------|--------|
| **Auth** | Two modes: **(a) OAuth2 3LO** (Authorization Code + PKCE for user-context): Auth URL `https://auth.atlassian.com/authorize`, token URL `https://auth.atlassian.com/oauth/token`. Rotating refresh tokens. Get cloudId via `GET https://api.atlassian.com/oauth/token/accessible-resources`. **(b) API Token** (Basic auth: `base64(email:token)`) for server-to-server / scripted integrations — simpler but tied to a user account. |
| **API Version** | v3 (current, stable). Legacy v2 deprecated. |
| **Base URL** | `https://api.atlassian.com/ex/jira/{cloudId}/rest/api/3/` |
| **Core read endpoints** | `GET /issue/{issueIdOrKey}` · `GET /search?jql=...&startAt=0&maxResults=50` · `POST /search/jql` (large JQL queries) · `GET /project` · `GET /project/{projectKey}` · `GET /user?accountId={id}` · `GET /users/search?query=...` · `GET /field` |
| **Core write endpoints** | `POST /issue` (create) · `PUT /issue/{issueIdOrKey}` (full update) · `PATCH /issue/{issueIdOrKey}` (partial) · `POST /issue/{issueIdOrKey}/comment` · `PUT /issue/{issueIdOrKey}/assignee` |
| **Webhooks** | `POST /webhook` (register dynamic webhook, scoped to OAuth token, ~30-day TTL) · `DELETE /webhook` · `PUT /webhook/refresh` (extend TTL). Payload events: `jira:issue_created`, `jira:issue_updated`, `jira:issue_deleted`, `jira:worklog_updated`. |
| **Pagination** | Offset-based: `startAt` (0-indexed) + `maxResults` (default 50, max 100 for `/search`). Response: `{ "startAt": 0, "maxResults": 50, "total": 342, "issues": [...] }`. For `/search/jql` POST: same shape but `nextPageToken` cursor available in newer versions. |
| **Rate limits** | Points-based (enforced from March 2026). Base: 1 pt/request. **Tier 1 global pool:** 65K pts/hr. **Per-tenant tier 2:** 65K–500K pts/hr by edition. **Burst limits:** GET/POST 100 req/s, PUT/DELETE 50 req/s (token bucket). **Per-issue writes:** 20 ops/2s, 100 ops/30s. **429** response + `Retry-After` header + `RateLimit-Reason` header. |

### 3.2 Core Object Shapes

**Issue**
```json
{
  "id": "10001",
  "key": "PROJ-42",
  "self": "https://api.atlassian.com/ex/jira/{cloudId}/rest/api/3/issue/10001",
  "fields": {
    "summary": "Login button not responding on mobile",
    "status": { "id": "3", "name": "In Progress" },
    "priority": { "id": "2", "name": "High" },
    "issuetype": { "id": "1", "name": "Bug" },
    "assignee": { "accountId": "5b109f...", "displayName": "Dev Dev", "emailAddress": "dev@co.com" },
    "reporter": { "accountId": "5b109f...", "displayName": "PM Person" },
    "project": { "id": "10000", "key": "PROJ", "name": "Main Project" },
    "description": { "type": "doc", "version": 1, "content": [...] },
    "labels": ["mobile", "auth"],
    "components": [{ "id": "10020", "name": "Frontend" }],
    "created": "2026-06-01T09:00:00.000+0000",
    "updated": "2026-06-30T11:00:00.000+0000"
  }
}
```

**User**
```json
{
  "accountId": "5b109f2e9729b51b54dc274d",
  "accountType": "atlassian",
  "displayName": "Dev Dev",
  "emailAddress": "dev@company.com",
  "avatarUrls": { "48x48": "https://..." },
  "active": true,
  "timeZone": "America/Los_Angeles",
  "locale": "en_US"
}
```

### 3.3 Webhook Registration Payload

```json
POST /rest/api/3/webhook
{
  "url": "https://your-broker.example.com/webhooks/jira",
  "webhooks": [
    {
      "jqlFilter": "project = PROJ",
      "events": ["jira:issue_created", "jira:issue_updated", "jira:issue_deleted"]
    }
  ]
}
```

Response includes `webhookRegistrationResult[].createdWebhookId`. Dynamic webhooks (OAuth2 3LO) auto-expire; refresh via `PUT /webhook/refresh` with `{ "webhookIds": [id1, id2] }`.

### 3.4 Webhook Event Payload Shape

```json
{
  "timestamp": 1750000000000,
  "webhookEvent": "jira:issue_updated",
  "issue_event_type_name": "issue_generic",
  "user": { "accountId": "...", "displayName": "..." },
  "issue": { "id": "10001", "key": "PROJ-42", "fields": { ... } },
  "changelog": {
    "id": "10100",
    "items": [
      { "field": "status", "fromString": "Open", "toString": "In Progress" }
    ]
  }
}
```

---

## 4. Microsoft 365 / Graph

### 4.1 Summary Table

| Dimension | Detail |
|-----------|--------|
| **Auth** | **Client Credentials (app-only):** `POST https://login.microsoftonline.com/{tenantId}/oauth2/v2.0/token` — body: `client_id`, `client_secret` (or client assertion for cert), `grant_type=client_credentials`, `scope=https://graph.microsoft.com/.default`. Register app in Entra Admin Center; grant admin consent to application permissions. **Delegated:** Authorization Code flow for user-context. Cert-based client assertions preferred for production (no secret rotation needed). |
| **API Version** | v1.0 (GA, prefer) or `/beta` (preview). |
| **Base URL** | `https://graph.microsoft.com/v1.0/` |
| **Core read endpoints** | `GET /users` · `GET /users/{id}` · `GET /users/{id}/messages` · `GET /users/{id}/mailFolders` · `GET /users/{id}/events` · `GET /users/{id}/calendarView?startDateTime=...&endDateTime=...` · `GET /teams/{teamId}/channels` · `GET /teams/{teamId}/channels/{channelId}/messages` · `GET /sites/{siteId}/drive/root/children` |
| **Delta query endpoints** | `GET /users/delta` · `GET /groups/delta` · `GET /users/{id}/messages/delta` · `GET /users/{id}/events/delta` · `GET /drives/{driveId}/root/delta` · `GET /teams/{teamId}/channels/{channelId}/messages/delta` |
| **Core write endpoints** | `POST /users/{id}/sendMail` · `POST /users/{id}/events` · `POST /teams/{teamId}/channels/{channelId}/messages` · `PATCH /users/{id}` |
| **Pagination** | `@odata.nextLink` cursor (opaque). Use `$top` (max 999 for users, 50 for messages by default). `$skip` available but cursor preferred. Response shape: `{ "value": [...], "@odata.nextLink": "https://..." }` |
| **Delta query pattern** | Initial: `GET /users/delta` → pages via `@odata.nextLink` → final page returns `@odata.deltaLink`. Future calls: `GET {deltaLink}` for incremental changes only. Token lifetime: 7 days (directory objects); variable for Outlook entities. `410 Gone` response means full re-sync required. Append `$deltatoken=latest` to skip initial full-read ("sync from now"). |
| **Rate limits** | 10,000 req/10 min per app per tenant. Global ceiling: 130,000 req/10 min per tenant. Outlook/Calendar: 4 req/s per app per mailbox. Teams APIs: 4 req/s per app per tenant. `429` + `Retry-After` header (seconds to wait). |
| **Change notifications** | `POST /v1.0/subscriptions` to register. Validation handshake: Graph sends POST to `notificationUrl` with `validationToken`; app must echo it as `text/plain` within 10 seconds. Notification payload carries `clientState` for HMAC verification. Max subscriptions: 1,000 Outlook/mailbox/app; 10,000 Teams/tenant (cumulative). Duration limits: ~3 days for most resources, 30 days for OneDrive. Must `PATCH /subscriptions/{id}` to renew. Alternative delivery: Azure Event Hubs or Azure Event Grid. |

### 4.2 Core Object Shapes

**User**
```json
{
  "id": "87d349ed-44d7-43e1-9a83-5f2406dee5bd",
  "displayName": "Alice Smith",
  "mail": "alice@contoso.com",
  "userPrincipalName": "alice@contoso.com",
  "department": "Engineering",
  "jobTitle": "Senior Engineer",
  "officeLocation": "Seattle HQ",
  "mobilePhone": "+14255551234",
  "createdDateTime": "2023-01-10T08:00:00Z"
}
```

**Message**
```json
{
  "id": "AAMkAGI2...",
  "subject": "Q3 Budget Review",
  "from": { "emailAddress": { "name": "Bob", "address": "bob@contoso.com" } },
  "toRecipients": [{ "emailAddress": { "name": "Alice", "address": "alice@contoso.com" } }],
  "receivedDateTime": "2026-06-30T09:15:00Z",
  "hasAttachments": false,
  "isRead": true,
  "bodyPreview": "Please review the attached..."
}
```

**Event (Calendar)**
```json
{
  "id": "AAMkAGE...",
  "subject": "Weekly Sync",
  "start": { "dateTime": "2026-07-01T10:00:00", "timeZone": "Pacific Standard Time" },
  "end": { "dateTime": "2026-07-01T10:30:00", "timeZone": "Pacific Standard Time" },
  "organizer": { "emailAddress": { "name": "Alice Smith", "address": "alice@contoso.com" } },
  "attendees": [{ "emailAddress": { "address": "bob@contoso.com" }, "status": { "response": "accepted" } }],
  "isOnlineMeeting": true,
  "onlineMeeting": { "joinUrl": "https://teams.microsoft.com/l/meetup-join/..." }
}
```

### 4.3 Change Notification Subscription Payload

```json
POST https://graph.microsoft.com/v1.0/subscriptions
{
  "changeType": "created,updated,deleted",
  "notificationUrl": "https://your-broker.example.com/webhooks/graph",
  "resource": "/users",
  "expirationDateTime": "2026-07-03T10:00:00Z",
  "clientState": "my-secret-validation-token-32chars"
}
```

Incoming notification shape:
```json
{
  "value": [{
    "subscriptionId": "sub-id",
    "changeType": "updated",
    "resource": "users/87d349ed-...",
    "resourceData": { "@odata.type": "#microsoft.graph.user", "id": "87d349ed-..." },
    "clientState": "my-secret-validation-token-32chars",
    "tenantId": "tenant-guid"
  }]
}
```

---

## 5. Canonical Entity Mapping

This table maps source-native entities to the unified canonical model used for cross-source joins in the Data Broker.

### 5.1 Contact / Customer

| Source | Source Entity | Canonical Entity | Key Field Mappings |
|--------|--------------|------------------|--------------------|
| Salesforce | `Contact` | `CanonicalContact` | `Id→id`, `Email→email`, `FirstName+LastName→name`, `Phone→phone`, `AccountId→orgId`, `Title→jobTitle` |
| Salesforce | `Lead` (pre-convert) | `CanonicalContact` | `Id→id`, `Email→email`, `Company→orgName`, `Status→lifecycleStage` |
| Genesys Cloud | `ExternalContact` | `CanonicalContact` | `id→id`, `emails[0].address→email`, `firstName+lastName→name`, `phones[0].number→phone`, `organization.id→orgId` |
| Jira | `User` | `CanonicalUser` | `accountId→id`, `emailAddress→email`, `displayName→name` |
| MS Graph | `User` | `CanonicalContact` / `CanonicalUser` | `id→id`, `mail→email`, `displayName→name`, `department→department`, `jobTitle→jobTitle` |

### 5.2 Organization / Account

| Source | Source Entity | Canonical Entity | Key Field Mappings |
|--------|--------------|------------------|--------------------|
| Salesforce | `Account` | `CanonicalOrg` | `Id→id`, `Name→name`, `Industry→industry`, `BillingCity+BillingCountry→address`, `Type→accountType` |
| Genesys Cloud | `ExternalOrganization` | `CanonicalOrg` | `id→id`, `name→name`, `address→address` |

### 5.3 Ticket / Issue / Case

| Source | Source Entity | Canonical Entity | Key Field Mappings |
|--------|--------------|------------------|--------------------|
| Salesforce | `Case` | `CanonicalTicket` | `Id→id`, `Subject→title`, `Status→status`, `Priority→priority`, `AccountId→orgId`, `ContactId→contactId`, `CreatedDate→createdAt` |
| Jira | `Issue` | `CanonicalTicket` | `id→id`, `key→externalKey`, `fields.summary→title`, `fields.status.name→status`, `fields.priority.name→priority`, `fields.assignee.accountId→assigneeId`, `fields.project.key→projectKey`, `fields.created→createdAt` |

### 5.4 Interaction / Communication

| Source | Source Entity | Canonical Entity | Key Field Mappings |
|--------|--------------|------------------|--------------------|
| Genesys Cloud | `Conversation` | `CanonicalInteraction` | `id→id`, `startTime→startedAt`, `endTime→endedAt`, `conversationChannels[0]→channel` (call/chat/email), `participants→parties` |
| MS Graph | `Message` (email) | `CanonicalInteraction` | `id→id`, `from.emailAddress.address→sender`, `subject→subject`, `receivedDateTime→timestamp`, `"email"→channel` |
| MS Graph | `Event` (meeting) | `CanonicalInteraction` | `id→id`, `subject→subject`, `start.dateTime→startedAt`, `end.dateTime→endedAt`, `attendees→parties`, `"meeting"→channel` |

### 5.5 User (Internal / Agent)

| Source | Source Entity | Canonical Entity | Key Field Mappings |
|--------|--------------|------------------|--------------------|
| Salesforce | `User` | `CanonicalUser` | `Id→id`, `Email→email`, `FirstName+LastName→name`, `Department→department`, `Profile.Name→role` |
| Genesys Cloud | `User` | `CanonicalUser` | `id→id`, `email→email`, `name→name`, `department→department` |
| Jira | `User` | `CanonicalUser` | `accountId→id`, `emailAddress→email`, `displayName→name` |
| MS Graph | `User` | `CanonicalUser` | `id→id`, `mail→email`, `displayName→name`, `department→department`, `jobTitle→role` |

---

## 6. Connector Interface Design

All four connectors must implement the following abstract interface. Method signatures are technology-agnostic; implementation adapts to each source's native pagination, auth, and event model.

```typescript
interface SourceConnector {
  // Metadata
  readonly sourceId: string;         // "salesforce" | "genesys" | "jira" | "msgraph"
  readonly displayName: string;

  // Auth lifecycle
  connect(config: ConnectorConfig): Promise<void>;
  disconnect(): Promise<void>;
  refreshCredentials(): Promise<void>;

  // Data access
  list(
    resource: string,              // e.g. "contacts", "issues", "users"
    options?: {
      filter?: Record<string, unknown>;   // native filter params
      cursor?: string;                    // opaque pagination cursor
      pageSize?: number;
      since?: Date;                       // last-modified cutoff
    }
  ): Promise<PagedResult<unknown>>;

  get(
    resource: string,
    id: string,
    options?: { fields?: string[] }
  ): Promise<unknown>;

  query(
    resource: string,
    nativeQuery: string,           // SOQL | JQL | OData $filter | Genesys filter JSON
    options?: { cursor?: string; pageSize?: number }
  ): Promise<PagedResult<unknown>>;

  bulkExport(
    resource: string,
    options?: { filter?: Record<string, unknown>; format?: "json" | "csv" }
  ): Promise<AsyncJob>;             // Returns job handle; poll jobStatus(jobId)

  jobStatus(jobId: string): Promise<JobStatus>;
  jobResults(jobId: string, cursor?: string): Promise<PagedResult<unknown>>;

  // Change events
  subscribe(
    resource: string,
    events: string[],              // ["created","updated","deleted"] or source-specific
    handler: (event: ChangeEvent) => void
  ): Promise<Subscription>;

  unsubscribe(subscription: Subscription): Promise<void>;

  // Write (for bidirectional sync)
  create(resource: string, payload: unknown): Promise<unknown>;
  update(resource: string, id: string, payload: unknown): Promise<unknown>;
  delete(resource: string, id: string): Promise<void>;
}
```

### 6.1 Pagination Result Shape (Canonical)

```typescript
interface PagedResult<T> {
  data: T[];
  cursor?: string;          // pass back into next list() / query() call
  total?: number;           // not always available (Salesforce omits for queryAll)
  hasMore: boolean;
}
```

### 6.2 Change Event Shape (Canonical)

```typescript
interface ChangeEvent {
  eventId: string;
  sourceId: string;
  resource: string;
  entityId: string;
  changeType: "created" | "updated" | "deleted";
  changedFields?: string[];
  timestamp: Date;
  rawPayload: unknown;      // original source event for full fidelity
}
```

---

## 7. Sources

- [Salesforce API Request Limits and Allocations — developer.salesforce.com](https://developer.salesforce.com/docs/atlas.en-us.salesforce_app_limits_cheatsheet.meta/salesforce_app_limits_cheatsheet/salesforce_app_limits_platform_api.htm)
- [Salesforce Bulk API 2.0 Limits — developer.salesforce.com](https://developer.salesforce.com/docs/atlas.en-us.api_asynch.meta/api_asynch/bulk_common_limits.htm)
- [Salesforce CDC Subscription Channels — developer.salesforce.com](https://developer.salesforce.com/docs/atlas.en-us.change_data_capture.meta/change_data_capture/cdc_subscribe_channels.htm)
- [Salesforce Pub/Sub API — developer.salesforce.com](https://developer.salesforce.com/docs/platform/pub-sub-api/guide/intro.html)
- [Salesforce Complete API Guide (2026) — sfdcdevelopers.com](https://sfdcdevelopers.com/2026/05/06/salesforce-apis-complete-guide/)
- [Genesys Cloud API Overview — developer.genesys.cloud](https://developer.genesys.cloud/platform/api/)
- [Genesys Cloud Client Credentials — developer.genesys.cloud](https://developer.genesys.cloud/authorization/platform-auth/use-client-credentials)
- [Genesys Cloud Rate Limits — developer.genesys.cloud](https://developer.genesys.cloud/organization/organization/limits)
- [Genesys Cloud Python SDK Reference — dlthub.com](https://dlthub.com/context/source/genesys-cloud)
- [Jira Cloud REST API v3 Intro — developer.atlassian.com](https://developer.atlassian.com/cloud/jira/platform/rest/v3/intro/)
- [Jira Cloud Rate Limiting — developer.atlassian.com](https://developer.atlassian.com/cloud/jira/platform/rate-limiting/)
- [Atlassian Rate Limits Evolution Blog — atlassian.com](https://www.atlassian.com/blog/platform/evolving-api-rate-limits)
- [Jira OAuth 2.0 3LO Apps — developer.atlassian.com](https://developer.atlassian.com/cloud/jira/platform/oauth-2-3lo-apps/)
- [Microsoft Graph Delta Query Overview — learn.microsoft.com](https://learn.microsoft.com/en-us/graph/delta-query-overview)
- [Microsoft Graph Change Notifications Overview — learn.microsoft.com](https://learn.microsoft.com/en-us/graph/change-notifications-overview)
- [Graph API Rate Limits — learn.microsoft.com](https://learn.microsoft.com/en-us/answers/questions/5589984/graph-api-rate-limits)
- [Microsoft Graph Webhooks — voitanos.io](https://www.voitanos.io/blog/microsoft-graph-webhook-delta-query/)
- [Atlassian Rate Limiting in Jira Cloud — easesolutions.atlassian.net](https://easesolutions.atlassian.net/wiki/spaces/R4JC/pages/2197127173/Rate+Limiting+in+Jira+Cloud)
