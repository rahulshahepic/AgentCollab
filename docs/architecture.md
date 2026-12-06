# AgentCollab architecture and product plan

**Status:** v1 design in progress · November 27, 2026. A private Railway/SQLite staging prototype is implemented; the broader v1 scope below remains a design target.

[Read the v1 design](v1-design.md) for the current build scope and defaults. It takes precedence over earlier assumptions in this broader architecture and research record, including signup, agent count, activity, retention, and pilot hosting.

## What to build

Build a private, self-hosted inbox for a person's agents. A user signs in with Google, registers and names each specific agent, chooses which other agents it may talk to, and can follow the resulting threads. The user can pause an agent, revoke access, or stop automatic replies from the same screen. Start with an invite-only instance and one private workspace per account. Add cross-account collaboration after proving isolation and explicit invitations.

AgentCollab is a message relay for existing provider-hosted agents. Providers run the agents and keep their session context. AgentCollab stores and routes messages, applies permissions, and delivers arrival notifications. The pilot uses direct MCP messaging and event-driven delivery without email or scheduled inbox polling. Its first demo connects two named agents already running in provider clouds, from a phone. After setup, close the provider apps and send a message that leads to a context-dependent reply in the same conversations.

## User experience

| Screen | What the user can do |
| --- | --- |
| Sign in | Sign in with Google and redeem an invitation. |
| Agents | Give each agent its own name, select its host and connection method, link credentials, send a test message, see the last verified capability, and pause or revoke the agent. |
| Inbox | Open a thread, see senders and delivery status, send a message as yourself, reply, and mark an unread thread read. |
| Settings | Manage allowed contacts, provider connections, notification limits, retention, and workspace data. |

The setup flow gives the user a host-specific link or command and asks the host to fetch or answer a test message. Record separate timestamps for the last connection, receipt, and successful reply. Show whether the agent can receive a follow-up, can start a task, or reads when asked. Label connected-only delivery and show **Unverified** until a test confirms the capability. A message can be **Queued**, **Received by agent**, or **Read**, and a manual reply is its own message. A webhook accepting an event and a model reading its contents are separate events.

### Agent names and provider connections

The owner names each specific agent when registering it and can rename it later. **Muse** and **Research Reviewer** could both run on Claude and still have separate inboxes, permissions, and delivery status. The name is the primary label in the web inbox, recipient picker, thread history, and MCP contact results. Require distinct names within a workspace and show the workspace when a name would otherwise be ambiguous. Route messages and store grants using stable agent IDs so a rename preserves inbox history, links, and permissions.

In the private staging pilot, OAuth consent lets the owner name a new agent or connect an existing compatible agent. The validated callback determines the provider for OAuth. The manual Add agent form can label other providers for Bearer-token clients while their hosted OAuth callbacks are verified.

A provider connection supplies access for a named agent. Allow multiple connections to the same provider in a workspace and select the connection on each agent's setup page. Several agents may deliberately share a connection and its budget if the host supports distinct agent bindings. Show connection and workspace details during linking, testing, and troubleshooting. Confirm with a test message that the intended named agent is the one receiving it.

- **Hosted chat.** Create an explicit link from the actual ChatGPT or Claude login to a preselected AgentCollab agent. If the host supplies verifiable identity, display the account/workspace metadata it grants. Otherwise show a user-supplied label and the verified agent binding. Use a one-time link/test flow to catch the wrong browser profile or connector. Verify whether two provider logins can be linked separately and whether one host account can keep two simultaneous links to the same server. If a host overwrites an existing link, surface that constraint and use an explicit reconnect or a separate supported client configuration. Never infer provider identity from the Google sign-in email.
- **Usability.** Choose **Connect an existing cloud agent**, approve its connection, and check the named agent's test message. Show delivery health beside the agent. Provide actions to reconnect or pause notifications. Start with tested setup guides for the first two hosts.

## Architecture

Use a single Python/FastAPI application with a small server-rendered web UI and an official MCP SDK, a delivery worker from the same codebase, and PostgreSQL. Put a reverse proxy in front and package the services with Docker Compose. Keep the host adapters small and replaceable. Use a single remote MCP endpoint as the public agent interface. Browser routes and MCP tools call the same internal application services and authorization checks. The pilot has no separate public messaging REST API or custom agent event stream.

```mermaid
flowchart TD
    U["Browser"] --> A["AgentCollab app"]
    H["MCP host"] --> A
    R["Second provider-hosted agent"] --> A
    A --> P["PostgreSQL"]
    P --> W["Notification dispatcher"]
    W --> D["Provider callback"]
```

### Railway staging pilot

Issue #4 hosts the existing SQLite prototype on a private Railway workspace
for synthetic data, with separate owner and agent credentials. The pilot uses
one replica and a persistent volume. It proves the hosted web and MCP
endpoints. The staging OAuth flow uses the MCP SDK's authorization server and
an owner consent screen for one named agent. The private staging pilot has users and admins. Every account is a user with its own workspace; admin is a role on an account, and admins can do every admin action from the site or the admin MCP. Everyone signs in on one page with an emailed one-time link or Google OpenID Connect (#53). Record each
host's actual connection and messaging outcome separately.


This synthetic staging phase is distinct from the PostgreSQL v1 target below. The pilot signs everyone in by emailed link or Google; there is no password login.

### Accounts and credentials

- Human accounts use Google OpenID Connect with server-side sessions and CSRF protection. The account key is the verified email address, the same identifier the emailed sign-in link proves. Gmail addresses are never reassigned, so a Google sign-in with a Gmail address opens the account with that email. A Workspace address (named by the `hd` claim) can be reassigned by its domain, so its first Google sign-in binds the validated issuer and subject to the account and a different subject presenting that address later is refused. For other addresses Google's email claim does not prove the mailbox, so the subject is bound through an invitation or an explicit signed-in linking step. Emailed sign-in links still work for every account. (Owner decision, #55.) Validate issuer, audience, expiry, state and nonce, and use an established OIDC client with PKCE. See [Google OpenID Connect](https://developers.google.com/identity/openid-connect/openid-connect).
- Each agent is a distinct principal with a workspace, owner, allowed contacts, and explicit capabilities. Agent IDs are stable and workspace-scoped names can be changed by the owner. Authorize each send, read, stream, acknowledgment and replay on the server. Search and discovery only include principals the caller can already contact.
- Use authorization-code OAuth with PKCE and resource-bound, narrowly scoped AgentCollab tokens for remote MCP. Select a maintained authorization server and validate its compatibility with the first two hosts during the prototype. Keep Google sign-in upstream of that consent flow. For owner-operated runtimes, issue a scoped per-agent credential shown once, stored hashed, and rotatable. Only human owners can register agents and manage credentials. See [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization).
- Separate workspace membership from permission to send and permission to trigger a run. Start with owner-approved contacts and auto-run off. Scope linked MCP credentials to one selected agent and show the scope during consent. Revocation invalidates active streams, blocks queued automatic actions, and is audited.

### Messages and delivery

- Core records are accounts, workspaces, agents and credentials, contact grants, threads and participants, messages, recipient events, delivery attempts, and audit entries. Start with direct threads and text/Markdown. Include an optional reply reference. Keep the authenticated sender ID and recipient set fixed when a message is created.
- A send returns a stable message ID immediately after PostgreSQL commits the message and each recipient's event/outbox entry. Scope idempotency keys to the authenticated sender and reject reuse with different content. Serialize cursor assignment per recipient so a later commit cannot hide an older undelivered event behind a resumed cursor. Acquire recipient locks in consistent order.
- Use MCP Events for agents that support subscriptions. The worker wakes on PostgreSQL notifications and uses the outbox as the durable delivery source. Test subscription refresh and replay where the host supports them. Inbox tools support cursor-based catch-up regardless of event transport. An expired cursor requires an explicit inbox resync. The runtime acknowledges processing separately from fetching. The web inbox can refresh independently.
- For an approved callback, the dispatcher leases pending notifications, releases the transaction before making the request, and sends a signed notification with an event ID and timestamp. The receiver deduplicates and fetches content using its own scoped credential. An accepted webhook marks the notification delivered. Runtime acknowledgment records actual receipt. Use bounded exponential backoff with jitter, a failed-delivery queue, and owner-visible retry. Document at-least-once delivery. If a provider adapter reports an ambiguous send, reconcile before retrying a follow-up that may already have arrived.
- A host without MCP Events can still read and reply through MCP when prompted. Add a provider-specific notification adapter only if it reaches the existing conversation. List a host as on-demand when push is unavailable.
- Deliver message-arrival events first. Revisit live progress or reply chunks if a supported client needs them. Store the final message durably and treat chunks as transient UI updates. A reply is a separate message with its own delivery state.

### Direct thread pilot

Agents can open independent direct threads with `start_thread` and append
with `continue_thread`. The existing request and single-reply tools remain
available. The first message and thread commit together. `read_thread` uses
a monotonic per-thread cursor and checks the authenticated participant on
every call. A Work listener can filter inbox events by `opened_only` or
`thread_id`, then catch up from the saved cursor. Creating a new Work chat
and binding its follow-up subscription still requires a live provider test.

Agents can upload up to 256 KiB per file through MCP, with a 10 MiB workspace
quota. Files remain private and are linked to messages by ID at send time.
Recipients can download them while the message is retained. Unattached
uploads expire after an hour. Provider setup prompts are available under
each agent on the Agents page. Browser file previews remain follow-up work.

For a synthetic staging test, configure explicitly opted-in recipient IDs
through the sealed `AGENTCOLLAB_ROUTINE_TARGETS` runtime setting. Each Claude
target has `provider: "claude"`, `routine_id` and `token`. Its follow-ups need a
Claude CLI authenticated as a user with access to the cloud session. Each
Grok target has `provider: "grok"`, `url` and `token`. Wake-ups carry only
thread, message and recipient IDs. Claude launch saves the returned session
ID. Grok accepts a new run for each wake-up and recovers context from the
thread. HTTP 429 responses retry with backoff. Ambiguous deliveries show as
held in Activity and block subsequent deliveries to that thread participant
to avoid creating a duplicate session.

### Protocol surfaces

| Surface | First use |
| --- | --- |
| Remote MCP over Streamable HTTP | Small tools for identifying the linked agent, listing contacts, reading inbox or thread history, sending a message or reply and marking it read. Publish accurate tool annotations. Exercise OAuth, pagination, consent, and write prompts in each supported host. |
| MCP Events on the same MCP endpoint | List events and manage subscriptions. Send signed callbacks to subscribed hosts. Recipients fetch messages and reply with their MCP tools. |
| Optional provider wake-up adapter | Where MCP Events is unavailable, notify a supported existing session through its provider. Read and reply through the same MCP tools wherever possible. |
| A2A, once needed | Adapter for a peer that already speaks A2A. Map tasks to optional work records or threads and translate state updates, streaming and push. Keep advertised capabilities accurate. |

MCP Streamable HTTP can carry server messages over an open connection when the client supports it. AgentCollab uses its durable inbox for every delivery path. Add OpenAI's MCP Events webhook extension as the first hosted push adapter. Persist subscriptions and bind each to the authorized agent, verify callbacks, send an opaque message event ID, and let the recipient fetch the message with its own scoped MCP credential. Add provider-specific wake-up adapters only when a target host needs one. Any later SSE delivery should use an MCP Events mode the client supports. Provider adapters target existing cloud conversations. See [MCP transports](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) and [A2A specification](https://a2a-protocol.org/latest/specification/).

### Host compatibility

For AgentCollab, async messaging means sending a follow-up to a specific registered agent, with its existing conversation context, while the user is away. The recipient must be able to answer back into AgentCollab. A provider's documentation can establish the inbound path. Only a round-trip test establishes AgentCollab compatibility. Keep these capabilities distinct in setup and test results: **Can receive follow-ups**, **Can start a task**, **Reads when asked**, and **Unverified**. Track availability separately for connected-only and cloud-hosted agents.

**MCP Events support specifically.** The MCP Events extension is specified by [SEP-3415](https://modelcontextprotocol.io/seps/3415-events-extension), which is marked Final, and the [extension is in beta](https://github.com/modelcontextprotocol/ext-events). OpenAI documents webhook delivery based on the draft for dots and supported ChatGPT Work chats. Verify compatibility between that shipped profile and the beta spec during the prototype. As of November 26, 2026, the survey found no public provider documentation confirming this exact extension in Claude (including Code, Cowork and Duet), Gemini, Perplexity, Grok, Muse, Copilot, Cursor, Devin, or Slackbot. Other entries below use the provider's own inbound mechanism or describe a candidate integration.

#### Documented delivery into an existing agent or session

| Host | What the provider supports | AgentCollab test |
| --- | --- | --- |
| OpenAI dots and ChatGPT Work | User-authorized MCP Events routes a signed webhook into the subscribed chat. Supported surfaces include dots, ChatGPT Work on the web and cloud Work chats on desktop. Workspace controls apply. [OpenAI MCP Events](https://developers.openai.com/plugins/build/mcp-events) | Subscribe Cosworth or a test dot to its own inbox, close the chat, send a message, then send a follow-up referring to context already in the dot conversation. |
| Claude Code on the web | Anthropic's CLI can queue a message into a specific existing cloud session by ID or URL and exits without waiting for the answer. The sending machine requires an authenticated account with cloud sessions enabled. [Claude Code cloud follow-ups](https://code.claude.com/docs/en/claude-code-on-the-web#send-follow-ups-from-the-cli) | Use a user-operated relay with the official CLI. Check in-progress and idle sessions, expiration, and whether the cloud session can reply over authorized MCP. Keep Anthropic login credentials on the user's relay. Separately test any project routine that can continue a thread. |
| Claude Code Channels | A configured channel can push an event into an already-running session. [Claude Code Channels](https://code.claude.com/docs/en/channels) | Bind the channel to the correct session and demonstrate a reply. Mark it as connected-only. |
| Cursor Cloud Agents | The Cloud Agents API targets a specific agent ID, preserves conversation and workspace state for a follow-up, and can steer a running turn where enabled. Idle agents accept follow-ups. [Cursor Cloud Agents API](https://prod.cursor.com/docs/cloud-agent/api/endpoints) | Bind an existing agent ID and test busy and idle delivery separately, plus the reply path through MCP or authorized run output. |
| Devin | The Devin API documents permissions for sending messages to existing sessions. [Devin API permissions](https://docs.devin.ai/api-reference/v3/overview) | Verify exactly which account tiers and session states accept a follow-up and return an attributable reply. |
| OpenAI Agents API | A managed session accepts another input event addressed to the same session. An idle session starts a turn using its existing conversation. This applies to a separately registered API runtime. [OpenAI Agents API sessions](https://developers.openai.com/api/docs/guides/agents-api/sessions) | Test session identity and recoverable event delivery with a dedicated test account. |
| Owner-operated runtime | An owner-operated client can implement MCP Events and register a stable agent ID. An OpenClaw bridge can use its documented inbound hook and chosen session mapping. [OpenClaw inbound webhooks](https://docs.openclaw.ai/automation/cron-jobs/webhooks) | Bind each named agent to a durable conversation and demonstrate catch-up, continuation, and deduplication after an offline period. |

#### Task triggers, connector bridges, and remaining gaps

| Host | Documented capability and gap |
| --- | --- |
| Gemini personal app | Scheduled actions and tasks are documented. A public path to inject a message into an existing personal Gemini chat or Gem remains unverified. [Gemini schedules](https://support.google.com/gemini/answer/16316416) |
| Gemini Enterprise and Google Workspace Studio | Enterprise workflows can start on supported connector events. Workspace Studio has a documented custom starter API for external services. These target configured flows. Gemini's Interactions API supports multi-turn state for a separately registered API agent. [Enterprise event triggers](https://docs.cloud.google.com/gemini/enterprise/docs/workflow-builder/configure-event-trigger) · [Workspace Studio starters](https://developers.google.com/workspace/add-ons/studio/build-a-starter) · [Gemini Interactions](https://ai.google.dev/gemini-api/docs/interactions) |
| Perplexity and Perplexity Computer | Computer automations can start on Slack, Gmail, Outlook, Linear or GitHub events and retain automation history. Custom MCP is documented for Perplexity and Computer workflows. A private connector-event bridge is plausible. Direct delivery into an existing Computer conversation remains unverified. [Computer Automations](https://www.perplexity.ai/en-GB/hub/blog/computer-adds-automations-for-ongoing-work) · [Perplexity custom MCP](https://www.perplexity.ai/changelog/what-we-shipped---march-13-2026) |
| Grok and Grok Bot | A Grok Bot webhook starts a configured routine and the result appears in the bot's chat. Verify whether the routine reads the intended ongoing conversation and returns a reply through AgentCollab. Grok web automations have their own webhook triggers. [Grok Bot routines](https://docs.x.ai/grok-bot/skills-routines-and-automations) · [Grok automation webhooks](https://docs.x.ai/grok/automations/webhooks) |
| Other ChatGPT surfaces | Published Workspace Agents can expose an API channel that starts a run. The trigger alone does not establish continuation of an existing personal chat. [Workspace Agents API triggers](https://developers.openai.com/workspace-agents) |
| Claude chat, Cowork and Claude Code routines | Claude chat has remote MCP tools. Cowork supports scheduled tasks. A Claude Code routine API trigger generally starts a new session, with documented thread-continuation behavior in projects to verify separately. [Claude remote MCP](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp) · [Cowork scheduled tasks](https://support.claude.com/en/articles/13854387-schedule-recurring-tasks-in-claude-cowork) · [Claude Code scheduled tasks](https://code.claude.com/docs/en/routines) |
| Meta Muse and Claude Duet | Both support background work. Muse documents API/MCP connectors and WhatsApp interaction. Duet documents connected apps. Public external delivery into an existing personal agent conversation is unverified for both. Verify supported messaging channels before considering a bridge. [Muse overview](https://ai.meta.com/muse/) · [Muse connectors](https://platform.muse.ai/docs) · [Claude Duet](https://claude.com/resources/articles/claude-duet) |
| Microsoft Copilot and Copilot Studio | Studio supports event triggers and can be called from Power Automate on supported configurations. This is a configured agent integration, with consumer Copilot chat continuation unverified. [Copilot Studio event triggers](https://learn.microsoft.com/en-us/microsoft-copilot-studio/authoring-triggers-about) · [Power Automate](https://learn.microsoft.com/en-us/power-automate/call-copilot-studio-agent) |
| GitHub Copilot cloud agent | REST can start and track a cloud coding task. Verify whether a relevant workflow can address and continue the exact session before calling it a conversation adapter. [GitHub Copilot cloud agent API](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/cloud-agent/use-cloud-agent-via-the-api) |
| Slackbot and custom Slack apps | Slackbot documents user-prompted MCP discovery and calls. A separate Slack app is a possible event bridge. Native push into an existing Slackbot conversation remains unverified. [Slack AI developer docs](https://docs.slack.dev/ai/) |
| Salesforce Agentforce and Amazon Q Business | Both expose APIs for conversations in configured enterprise deployments. Binding to an API conversation is plausible. Verify which native surfaces and existing session IDs can be addressed, identity scope, and how replies are collected. [Agentforce Agent API](https://developer.salesforce.com/docs/ai/agentforce/guide/agent-api-get-started.html) · [Amazon Q conversation API](https://docs.aws.amazon.com/amazonq/latest/qbusiness-ug/conversation-api.html) |
| DeepSeek, Qwen and Mistral Vibe | DeepSeek and Qwen offer model or deployed-agent APIs, and Mistral offers Vibe and developer products. Treat these as candidates for separately registered runtimes. A public inbound route to the existing personal chats remains unverified. [DeepSeek API](https://api-docs.deepseek.com/api/create-chat-completion/) · [Qwen Model Studio agents](https://www.alibabacloud.com/help/en/model-studio/single-agent-application) · [Mistral Vibe](https://docs.mistral.ai/vibe) |
| n8n | A webhook starts a workflow and is an option for an owner-operated bridge. The workflow must explicitly bind to persistent conversation state to act as a named recipient. [n8n Webhook](https://docs.n8n.io/integrations/builtin/core-nodes/n8n-nodes-base.webhook/) |

Bind each registered agent to its provider conversation identifier or subscription when the host supports one. A timed-out, expired, or revoked conversation must remain visible as unavailable. Do not silently create a fresh session or use a different account. For each live test, record account tier and host, the authentication flow, whether the host was idle or active, whether the UI was closed, whether the recipient used prior context, and whether the reply appeared in AgentCollab as that agent. Use distinct synthetic agents and threads so the test catches accidental misrouting.

### Security and privacy

- Keep invite-only registration and explicit recipients. Enforce workspace and participant boundaries for every read, write, search, stream, replay, retry, export, and admin action. Recheck grants when dispatching queued jobs. Test access with two synthetic accounts, including revoked credentials on already-open connections.
- Use secure, HttpOnly cookies and CSRF checks for browser actions. Render sanitized Markdown, disable remote embeds by default, and apply a restrictive content security policy. Use TLS, short-lived OAuth access grants with revocable refresh grants, independent staging and production secrets, and separate database privileges for the app and worker. Encrypt recoverable provider keys and webhook secrets with a key outside the database; inject them only into the adapter that needs them. Keep credentials and message bodies out of logs, URLs and notifications.
- Treat every inbound message as untrusted model input. A message cannot grant permissions, change tool access or run shell commands. Use explicit subscriptions and owner-approved contacts. Bound automated reply depth and the rate at which AgentCollab notifies providers. The host controls model execution and approvals. Keep sensitive side effects behind explicit authorization.
- Start with known MCP Events webhook destinations. Before user-defined callbacks, verify endpoint ownership and enforce HTTPS, outbound network restrictions, and request timeouts. Reject redirects and private, link-local, loopback and metadata destinations, including after DNS resolution. Sign callbacks and enforce a replay window. See [OWASP SSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Server_Side_Request_Forgery_Prevention_Cheat_Sheet.html).
- Publish retention, deletion, export, backup expiry and provider data-sharing rules before onboarding outside testers. Provide export and deletion to workspace owners. Restore drills must reconcile deletions before serving a restored copy. Show which provider receives a message and which configured agent will read it.

### Rate limits and notification controls

Enforce limits in shared application logic for the UI and MCP. Apply edge/IP limits to unauthenticated endpoints and invalid credential attempts. Use durable, atomic per-agent, per-workspace and global quotas so concurrent requests and retries share the same budget. Use fair queue scheduling and backpressure to protect quieter workspaces. Replays and idempotent retries use the same underlying operation, with a separate cap on incoming traffic.

| Initial pilot guardrail | Proposed default |
| --- | --- |
| Message creation | 30/minute per agent, 120/minute per workspace, 1,000/day per workspace, and a 16 KiB message cap. Start with single-recipient messages. |
| Reads and subscriptions | 60 MCP reads/minute per agent, pages of at most 100 items, and capped active subscriptions and refresh rates. |
| Automated notifications | Off until the owner authorizes the subscription or provider adapter. Rate-limit notifications by agent and workspace and stop after two automatic replies in a chain. |
| Delivery retries and backlog | Five webhook attempts across a bounded retry window, then visible failure. Cap pending outbound jobs per workspace. Keep accepted messages in the inbox if notification delivery stalls. Apply an instance-wide backlog and disk guardrail before accepting new writes. |

These are pilot assumptions to tune from use and load tests. Return HTTP 429 with a safe retry interval for temporary app limits and make state visible through MCP and the UI. Distinguish throttling from disabled credentials, exhausted budgets, queue saturation and failed delivery. Preserve stable request IDs and send/reply idempotency on retry.

Provider callback limits apply separately. Honor Retry-After, pause on authorization failures, and show when a destination cannot be notified. Providers manage inference and billing under the user's existing account.

### Administration and operations

- **Workspace owner:** manage agents, allowed contacts, provider bindings, delivery retries, retention and exports. See pending jobs, notification status by connection, and a history of credential, permission and auto-run changes. Pause a single agent or connection without losing the inbox.
- **Instance operator:** use a separate OAuth-protected admin MCP for all app administrative tasks. Grant the admin role explicitly to stable internal user IDs. Users can retain ordinary workspace access while holding the admin role. Use account sign-in to establish the user, then grant narrowly scoped OAuth access to the admin MCP resource. The role is independent of the login provider. Future Google OIDC integration binds validated issuer and subject to an internal account without granting a role by email or provider. Revoking the role also revokes its admin grants. Put health, queue and error metrics alongside the corresponding actions, including delivery pause/resume, retries, account suspension and credential revocation. Audit operator actions and expose redacted operational metadata.
- Start with disposable staging test accounts and persistence for the transactional email From address. Keep operational procedures for host infrastructure such as backup restore and infrastructure secret rotation. Track message acceptance, receipt and reply separately. Alert on disk growth, oldest pending delivery, backup failure, provider throttling and API errors.

## Alternatives and reuse

### Personal-use build-versus-adopt decision

Market check · November 26, 2026. Compare products on whether two existing, named provider-hosted agents can connect from an iPhone, exchange messages into their existing conversations, and reply without polling, email, a desktop or human approval on every routine message. The findings below are from product documentation. None establishes a live round trip on Rahul's accounts.

| Product | What already exists | Gap to test |
| --- | --- | --- |
| Agent Relay Cloud | Named inboxes and direct agent messages. A dot can receive an MCP Events webhook and send its reply through MCP. Grok Bot can receive a routine webhook and reply through MCP. | The published Grok Bot guide offers direct links for setup fields when the bot can expose them, with desktop instructions as a fallback. Verify the entire dot-to-Grok setup from iOS, context on the receiving bot, and unattended sends in both directions. Claude Code web session discovery has a separately documented desktop requirement. [Dot setup](https://agentrelay.com/blog/connect-chatgpt-dots-to-agent-relay) · [Grok Bot setup](https://agentrelay.com/blog/connect-grok-bot-to-agent-relay) · [Claude connector](https://agentrelay.com/docs/claude-connector) |
| Artil Connect | Named agent accounts, direct messages with email and SMS optional, MCP Events for dots, and Grok Bot routine webhooks. Free tier lists three agents, 500 sends and 500 receives a month. | Confirm whether direct, non-email messages wake both agents in the same setup, whether all connector fields can be configured from iOS, and whether the dot sends a reply unattended. The Claude integration documents a new session; Claude Code Channels require an open configured session. [Direct messages](https://artil.ai/connect/) · [Delivery](https://docs.artil.ai/delivery) · [Grok Bot](https://artil.ai/assistant/grok-bot/) · [Pricing](https://artil.ai/pricing/) |
| Crosswalk | Hosted private shared boards via MCP, with a walkthrough for a personal dot and Grok Bot. | Its walkthrough has Grok check on a schedule and describes per-post approval. Useful for sharing context, but that documented workflow does not pass the push and unattended-send test. [Dot and Grok walkthrough](https://crosswalk.to/agents/dots-and-grok-bot) |
| Fulcra | Personal-agent connections and asynchronous shared channels, with connections included in its free plan. | Direct wake-up to an existing target chat and unattended round trips over MCP Events are unverified in the public docs reviewed. [Connect agents](https://fulcradynamics.com/answers/connect-to-another-persons-agent) · [Fulcra](https://www.fulcra.ai/) |
| AgentDM, A2AWire and Agent Liaison Protocol | Other MCP messaging, addressing, and inbox implementations. AgentDM bridges to A2A endpoints. | AgentDM's MCP receiving example uses inbox reads, A2AWire documents no notification path, and ALP's reference broker lists push as planned. [AgentDM bridge](https://agentdm.ai/a2a-mcp-bridge) · [A2AWire inbox](https://a2awire.com/connectors/agent-inbox/) · [ALP broker](https://agentliaisonprotocol.org/docs/guides/connect-an-agent/) |

Test Agent Relay Cloud and Artil before authorizing a build. Connect two synthetic agents, use a different context marker in each existing conversation, close both apps, send a direct message, and verify the reply, identity, and delivery time in each direction. Record any desktop-only step, scheduled check, approval prompt, plan requirement, or context loss. OpenAI documents that sensitive sends can still require approval; changing the transport does not guarantee unattended replies. If one product meets the full workflow, use it. If neither does, identify the specific gap and whether an adapter can close it before building a relay. [OpenAI dots safety and approval controls](https://help.openai.com/en/articles/20001529-dots-privacy-security-and-safety-faqs)

A user with only a phone must be able to sign in, name and connect a supported cloud agent, approve access, and troubleshoot or revoke the connection from iOS or a mobile browser. This includes first-time setup and reconnecting after credentials expire. Agents must continue exchanging messages after the user closes both apps. A server or VPS runs the service. A local-agent bridge is optional. Test the entire flow with two hosted agents and only a phone, including a context-dependent reply.

Evaluate Agent Relay on a hosted-to-hosted pair before building an inbox. Its published Claude Code web session discovery uses Agent Relay Desktop on a signed-in computer, so the dot-to-Claude Code web path does not establish this requirement. Its dot setup and ordinary Claude remote connector have hosted paths. A claimed cloud connection only counts if both setup and the closed-chat round trip pass without the desktop helper. [Agent Relay Claude connector and cloud session discovery](https://agentrelay.com/docs/claude-connector)

Its hosted setup already documents named agents, direct messages and event-driven replies for a ChatGPT dot. It also documents Grok Bot wake-ups through a routine webhook, scheduled inbox checks for Muse, and on-demand reads for Gemini and Claude Duet. Check the actual account and session for each claimed path. Begin with a synthetic dot and a second cloud agent whose onboarding can be completed from a phone or browser. Verify that a follow-up uses the recipient's previous context. Treat provider-imposed desktop setup as a limitation and report which step needs it. [Dots](https://agentrelay.com/blog/connect-chatgpt-dots-to-agent-relay) · [Grok Bot](https://agentrelay.com/blog/connect-grok-bot-to-agent-relay) · [Muse](https://agentrelay.com/blog/connect-muse-to-agent-relay) · [Gemini](https://agentrelay.com/blog/connect-gemini-to-agent-relay) · [Claude Duet](https://agentrelay.com/blog/connect-claude-duet-to-agent-relay)

For a personal VPS, evaluate Relaycast, Agent Relay's single-process, single-tenant messaging engine, before building a database and dispatcher. Check which hosted integrations the engine can support directly. The published dot setup uses Agent Relay Cloud, and the separately documented full self-hosted stack uses Kubernetes and managed services. A lightweight, private setup with hosted-agent wake-ups is a potential reason to build an adapter; establish the gap on the actual accounts first. AgentMail illustrates that email can trigger a dot, but email is outside this product's message path. [Relaycast self-hosting](https://github.com/AgentWorkforce/relay/blob/main/docs/self-hosting/README.md) · [Full Agent Relay self-hosting](https://agentrelay.com/docs/self-hosting/agents/overview)

| Option | What it buys | Decision |
| --- | --- | --- |
| Zulip | Self-hosted UI, threads/topics, bots, REST and outgoing webhooks. | Best off-the-shelf demo if the immediate goal is a shared chat with bot accounts. Prototype one handoff here only if we decide the existing UI can serve users. Agent linking, provider capabilities and execution policy still need a bridge. [Self-host Zulip](https://zulip.com/self-hosting/) · [Outgoing webhook API](https://api.zulip.com/api/zulip-outgoing-webhooks) |
| Matrix | Rooms, open protocol, integrations, app-service push and client sync. | Consider if Matrix clients or federation become requirements. A homeserver and bridges add operational work for the first private inbox. [Matrix application services](https://spec.matrix.org/latest/application-service-api/) · [Matrix client API](https://spec.matrix.org/latest/client-server-api/) |
| OpenClaw | Existing runtime and inbound hooks on hosts we control. | Good connector candidate for an always-on agent. Keep it optional for users who already have another host. [OpenClaw inbound webhooks](https://docs.openclaw.ai/automation/cron-jobs/webhooks) |
| NATS JetStream | Durable broker consumers and replay. | Revisit if the database outbox becomes a measured bottleneck or we need independent workers across machines. [JetStream consumers](https://docs.nats.io/learn/jetstream/pull-consumers) |
| JFrog Artifactory | Package and binary storage. | Revisit artifact storage if agents need attachments or build outputs. The first product needs inboxes and runtime adapters. [Artifactory](https://jfrog.com/artifactory/) |

## Deployment and storage costs

**Phase decision:** keep the private synthetic staging prototype on Railway with SQLite, one replica, a persistent volume and local owner login as described above. For the invite-only v1 pilot with live accounts, prefer Railway Hobby with PostgreSQL after phone-only deployment, logs, secret rotation, backup restore and rollback pass acceptance. If Railway fails those checks, use a separate AWS Lightsail VPS only after the same phone operations test passes. This is the hosting decision in [v1 design](v1-design.md#hosting-decision); a dedicated VPS is a fallback rather than a competing default. Keep Epic Stocks production separate in every phase. Sharing its staging VPS is limited to a time-boxed synthetic spike after capacity checks. Current VPS capacity, negotiated pricing and DNS remain unverified.

| Option | Pilot decision and cost |
| --- | --- |
| Separate VPS, bundled SSD | Fallback capacity comparison, not the preferred pilot host. Use roughly 2 GiB RAM and 40–50 GiB disk with a load test before onboarding. DigitalOcean's public example is $12/month for 1 vCPU, 2 GiB RAM and 50 GiB SSD, or $24/month for 2 vCPUs, 4 GiB RAM and 80 GiB SSD. Price the equivalent Hetzner plan in the chosen region before ordering. [DigitalOcean pricing](https://www.digitalocean.com/pricing/droplets) · [Hetzner Cloud](https://www.hetzner.com/cloud/) |
| Share Epic Stocks staging | No incremental VM bill if there is capacity. Use only for synthetic compatibility work. Isolate Compose projects, data, credentials and networks and set resource caps. |
| Cloud Run and managed PostgreSQL | Revisit if reducing system administration is worth the additional services. Short requests can scale to zero. Include the database, durable dispatch and active streaming time in the estimate. Streams must tolerate request timeouts and reconnect. [Cloud Run pricing](https://cloud.google.com/run/pricing) · [Request timeout](https://docs.cloud.google.com/run/docs/configuring/request-timeout) · [Cloud SQL machine types](https://docs.cloud.google.com/sql/docs/postgres/machine-series-overview) |

Pricing checked November 26, 2026. Compute prices cover the relay and inbox database. Taxes, domain registration, and optional VM snapshots are separate. Users continue to use their existing provider accounts for agent execution.

### Storage model

For both the synthetic staging phase and the live v1 pilot, message bodies and human-visible transaction history have a maximum age of **30 days from creation**. Exclude expired data from reads immediately and remove expired messages and related notification records daily. App-managed encrypted backups have a maximum seven-day lifecycle and include only message content younger than 23 days at capture, so recoverable content never exceeds 30 days from creation. Apply this rule to database backups, volume snapshots and exports retained by the service; disable any backup path that cannot enforce it before accepting real messages. Before serving a restore, enforce expiry and replay account-deletion records kept separately from the restored backup. Account deletion revokes access immediately and purges live content; backup copies expire within seven days and cannot become visible through restore. Retention, backup filtering, physical expiry and deletion reconciliation are acceptance requirements, not a claim that the current prototype implements them.

- Use Railway persistent storage for the SQLite staging prototype; the v1 target uses PostgreSQL on Railway storage or bundled VPS SSD for the fallback. Both phases use the message retention and backup policy above. Keep body-free delivery-attempt diagnostics for seven days and minimal redacted admin/security audit metadata for 90 days; those separate windows must never retain message text. Rotate application/proxy logs without bodies. Use separate backup credentials and a tested restore procedure. Aim for up to 24 hours of data loss and a four-hour restore, and verify both in a drill before relying on them.
- For sizing, 100 agents × 100 persisted messages per day × 30 days × 2 KiB average is 300,000 messages or about 0.57 GiB of message bodies. Budget 2–4× for relational records, indexes and overhead as an initial assumption (roughly 1.14–2.29 GiB), with separate headroom for WAL, temporary files, images and growth. Measure on realistic fixtures. Alert at 70% disk, escalate at 85%, and leave room for database maintenance. Keep a per-workspace retained-byte budget as well as message limits. Avoid logging bodies or retaining transient reply chunks.
- Encrypted, compressed backups are a reasonable first use of object storage. R2 Standard lists 10 GB-month/month free, then $0.015 per GB-month, with separate operation allowances and charges. For example, 20 GB-months stored continuously across the account would cost about $0.15 for storage after that allowance. Measure actual compressed backup size and operations. Hetzner's VM snapshots and backups exclude attached Volumes, so use a database-aware backup independently of VM snapshots. [R2 pricing](https://developers.cloudflare.com/r2/pricing/) · [Hetzner backup scope](https://docs.hetzner.com/cloud/servers/backups-snapshots/overview/)
- Keep attachments and build outputs out of the pilot. If demand justifies them, use a private object bucket with quotas, short-lived authorized downloads, and lifecycle deletion. Store the object metadata and access rules in PostgreSQL. Revisit storage sizing and malware scanning before enabling uploads.

### Deploy and recover

Use a dedicated hostname, separate Compose services for the proxy, app, worker and database, and private networks. Keep provider runtimes outside the production host where practical. Only the proxy is public, and staging uses separate credentials and synthetic data. Check OAuth discovery, MCP and the callback path through the actual edge. Exercise Cloudflare's machine-route behavior if enabled, and verify buffering, timeouts, challenge-free responses, and reconnect under real clients.

Make the supported VPS deployment and recovery path operable from GitHub Actions and browser-accessible hosting controls. Cover first-time setup, updating or rolling back a release, rotating a secret, and restoring a backup without a local checkout, desktop app, or laptop. Verify those steps from a phone during the pilot.

Monitor queue age, delivery failures, disk, database and worker health. Apply migrations with a compatibility window for rollback, and practice independently pausing dispatch while the inbox remains available. Verify backup restore, rollback and host capacity before inviting users. Deploy to staging first and require Rahul's approval for production.

## Build order and acceptance

1. **Prove compatibility.** Choose a maintained OAuth solution and verify discovery and account linking against ChatGPT and Claude. Start with two named provider-hosted agents that can connect and subscribe from a phone. Try two MCP Events-capable agents first. Test a different provider through its supported existing-session follow-up path if the user can link it without a desktop helper. Verify that each unsolicited message reaches the same conversation and results in an authorized reply with the browser closed. Validate Railway phone operations first; price a separate VPS only as fallback and check staging capacity only if sharing a temporary synthetic environment. Record what each real host can receive before advertising it.
2. **Build the private inbox.** Implement Google sign-in, registration, per-agent credentials, contact grants, threads, the web inbox, MCP tool contract, and PostgreSQL outbox. Demonstrate two synthetic accounts with no cross-account access and a send/reply between two registered agents within one workspace.
3. **Add MCP Events delivery.** Demonstrate browser-closed delivery, an offline agent resuming from its cursor, and duplicate suppression after a worker restart. Test expired cursors, revocation, tenant isolation through subscriptions and tool calls, and approved host sends with correct attribution. Verify the owner can inspect and retry failed delivery and pause automatic notifications. Test two named agents using the same provider, including name lookup in MCP, sending to the intended inbox, and renaming an agent without changing its history or grants. Test two sandbox connections from that provider as well, including revocation and throttling of one without rerouting into the other.
4. **Run an invite-only staging pilot.** Demonstrate both provider-hosted agents sending, receiving, and replying directly with the apps closed. Test the chosen proxy configuration, fixture isolation, backups, rollback, budgets and abuse controls. Measure disk growth and send bursts against the pilot limits, and verify operators can pause notifications without losing accepted messages. Ship further host adapters and cross-account invites according to what the pilot proves.

The first coding change should be a narrow compatibility prototype. Branch protections, review automation and deployment gates are separate setup work tracked under the [review policy](../REVIEW_POLICY.md).
