# API

## Declaring what a server offers

Use [`aiohttp_tiny_mcp.Text`](../guide/tools.md#multiline-text-in-the-console)
for a string argument that needs a text area in the Console.

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.Registry
   :members:

.. autoclass:: aiohttp_tiny_mcp.Icon
   :members: from_bytes, from_file, from_files

.. autoclass:: aiohttp_tiny_mcp.Icons

.. autoclass:: aiohttp_tiny_mcp.Cache
   :members: ttl, set_ttl

.. autoclass:: aiohttp_tiny_mcp.CacheHint
```

## Extensions and skills

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.Extension
   :members: method, resource

.. autoclass:: aiohttp_tiny_mcp.extensions.skills.Skills
   :members: from_directory

.. autoclass:: aiohttp_tiny_mcp.extensions.tasks.Tasks

.. autoclass:: aiohttp_tiny_mcp.TaskHandle

.. autoclass:: aiohttp_tiny_mcp.TaskStatus
   :members: is_final

.. autoclass:: aiohttp_tiny_mcp.server.task_records.TaskRecords
   :members: set_result, set_error, set_status, set_cancelled, find

.. autoclass:: aiohttp_tiny_mcp.monty.CodeMode
   :members: function
```

See [Extensions and skills](../guide/extensions.md) for registration, resources
and tools, and [Tasks](../guide/tasks.md) for tools that return a task. Loading
directories requires `aiohttp-tiny-mcp[skills]`. See [Code Mode](../guide/code-mode.md)
for `CodeMode`, which requires `aiohttp-tiny-mcp[monty]` on Python 3.11 or later.

## Serving it

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.Endpoint
   :members: app, setup, routes, view

.. autoclass:: aiohttp_tiny_mcp.SseEndpoint
   :members: setup, routes, aclose

.. autofunction:: aiohttp_tiny_mcp.run_stdio
```

## Inside a handler

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.Exchange
   :members: ask, answered, accepted, action, answers, log, logs, progress,
             completion, completed, can_complete,
             session, sessions, state, client_info, can_ask, cancel,
             wait_cancelled

.. autoclass:: aiohttp_tiny_mcp.CompletionRequest

.. autoclass:: aiohttp_tiny_mcp.CompletionMessage

.. autoclass:: aiohttp_tiny_mcp.CompletionResult
   :members: from_reply, text

.. autofunction:: aiohttp_tiny_mcp.elicit

.. autofunction:: aiohttp_tiny_mcp.elicit_accept

.. autofunction:: aiohttp_tiny_mcp.elicit_decline

.. autofunction:: aiohttp_tiny_mcp.elicit_cancel

.. autoclass:: aiohttp_tiny_mcp.NeedInput

.. autoclass:: aiohttp_tiny_mcp.protocol.core.Answer
   :members:
```

## Middlewares

See [Middlewares](../guide/middlewares.md). Pass them to `Registry(middlewares=...)`.

```{eval-rst}
.. autodata:: aiohttp_tiny_mcp.Handler

.. autodata:: aiohttp_tiny_mcp.Middleware
```

## Sessions and state

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.storage.sessions.Session
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.sessions.SessionAccess
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.sessions.SessionStore
   :members:

.. autoclass:: aiohttp_tiny_mcp.MemorySessionStore

.. autoclass:: aiohttp_tiny_mcp.server.request_state.RequestStates
   :members:
```

## Events

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.storage.hub.Hub
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.hub.Event

.. autoclass:: aiohttp_tiny_mcp.storage.hub.Subscription
   :members:

.. autoclass:: aiohttp_tiny_mcp.MemoryHub

.. autofunction:: aiohttp_tiny_mcp.storage.hub.topic
```

## On SQLite

Both backends on one file, for workers on one machine. Needs `aiosqlite`:
install `aiohttp-tiny-mcp[sqlite]`. See [Stores and hubs](../deployment/stores.md#on-sqlite).

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.storage.sqlite.SqliteStorage
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.sqlite.SqliteSessionStore

.. autoclass:: aiohttp_tiny_mcp.storage.sqlite.SqliteHub
```

## Streams

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.SSEResponse
   :members: send, send_json, comment, close, closed

.. autoclass:: aiohttp_tiny_mcp.transport.sse.SSEEvent
   :members: to_bytes

.. autofunction:: aiohttp_tiny_mcp.transport.sse.read_sse
```

## On Redis

Both backends on a Redis server, for workers on more than one machine. Needs
`redis`: install `aiohttp-tiny-mcp[redis]`. See
[Stores and hubs](../deployment/stores.md#on-redis).

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.storage.redis.RedisStorage
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.redis.RedisSessionStore

.. autoclass:: aiohttp_tiny_mcp.storage.redis.RedisHub
```

## On PostgreSQL

Both backends on a PostgreSQL server. Needs `psycopg`: install
`aiohttp-tiny-mcp[postgres]`. See
[Stores and hubs](../deployment/stores.md#on-postgresql-1).

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.storage.postgres.PostgresStorage
   :members:

.. autoclass:: aiohttp_tiny_mcp.storage.postgres.PostgresSessionStore

.. autoclass:: aiohttp_tiny_mcp.storage.postgres.PostgresHub
```

## Many tenants

See [principal and storage namespaces](../guide/auth.md#principal-and-storage-namespaces)
for verified identity mapping, and [multitenancy](../deployment/multitenancy.md)
for storage behavior.

```{eval-rst}
.. autofunction:: aiohttp_tiny_mcp.storage.namespaces.scoped
```

## Authentication

Start with the [authentication guide](../guide/auth.md) for configuration,
subclass examples, multiple policies, client credentials, and permissions.
The classes below provide the API reference.

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.auth.Authentication
   :members:

.. autodata:: aiohttp_tiny_mcp.auth.Source

.. autoclass:: aiohttp_tiny_mcp.auth.Header

.. autoclass:: aiohttp_tiny_mcp.auth.Query

.. autofunction:: aiohttp_tiny_mcp.auth.read_credential

.. autoclass:: aiohttp_tiny_mcp.auth.BasicAuth
   :members:

.. autoclass:: aiohttp_tiny_mcp.auth.StaticBasicAuth
   :members:

.. autoclass:: aiohttp_tiny_mcp.auth.Authorization
   :members:

.. autoclass:: aiohttp_tiny_mcp.auth.Principal
   :members: holds, expired, identity

.. autoclass:: aiohttp_tiny_mcp.auth.TokenVerifier

.. autoclass:: aiohttp_tiny_mcp.auth.StaticVerifier
   :members:

.. autofunction:: aiohttp_tiny_mcp.auth.principal_from_claims

.. autoclass:: aiohttp_tiny_mcp.auth.jwt.JWTVerifier
   :members:

.. autoclass:: aiohttp_tiny_mcp.auth.jwt.HMACJWTVerifier

.. autoclass:: aiohttp_tiny_mcp.auth.jwt.PublicKeyJWTVerifier

.. autoclass:: aiohttp_tiny_mcp.oauth.OAuthServer
   :members: resource, routes, setup, cleanup_ctx, is_public, revoke

.. autoclass:: aiohttp_tiny_mcp.oauth.OAuthClient

.. autoclass:: aiohttp_tiny_mcp.oauth.OpaqueTokens
   :members: issue, verify, revoke

.. autoclass:: aiohttp_tiny_mcp.oauth.AbstractCipher
   :members: encode, decode

.. autoclass:: aiohttp_tiny_mcp.oauth.KECCAKCipher

.. autoclass:: aiohttp_tiny_mcp.oauth.EncryptedTokens
   :members: issue, verify, decode

.. autoclass:: aiohttp_tiny_mcp.oauth.OAuthProvider

.. autoclass:: aiohttp_tiny_mcp.oauth.Identity

.. autofunction:: aiohttp_tiny_mcp.oauth.github.GitHub
```

## Clients

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.Client
   :members: initialize, list_tools, call_tool, list_resources, read_resource,
             list_resource_templates, list_prompts, get_prompt, complete, listen,
             set_log_level, request_method

.. autoclass:: aiohttp_tiny_mcp.client.stdio.StdioClient
   :members: spawn

.. autoclass:: aiohttp_tiny_mcp.ClientError

.. autoclass:: aiohttp_tiny_mcp.TransportError
```

## Revisions

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.protocol.adapter.Adapter
   :members: version, can_ask, can_push_ask, can_push_request, asks_in_arguments, has_handshake,
             allows_batch, carries_state, decode, encode, describe_tool,
             capabilities

.. autoclass:: aiohttp_tiny_mcp.protocol.selection.AdapterSet
   :members:
```

## The normalized core

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.protocol.core.Operation
   :members:
   :undoc-members:

.. autoclass:: aiohttp_tiny_mcp.protocol.core.FailureKind
   :members:
   :undoc-members:

.. autoclass:: aiohttp_tiny_mcp.protocol.core.Call

.. autoclass:: aiohttp_tiny_mcp.protocol.core.Value

.. autoclass:: aiohttp_tiny_mcp.protocol.core.NeedsInput

.. autoclass:: aiohttp_tiny_mcp.protocol.core.Failure

.. autoclass:: aiohttp_tiny_mcp.protocol.core.ClientProfile
```

## Client OAuth

See [Client OAuth](../guide/client-oauth.md) for registration, callback handling,
credential storage, and refresh behavior.

```{eval-rst}
.. autoclass:: aiohttp_tiny_mcp.OAuth
   :members: begin, complete, cancel, login, token

.. autoclass:: aiohttp_tiny_mcp.OAuthCallback
   :members: begin, handle, wait, cancel, routes, setup

.. autoclass:: aiohttp_tiny_mcp.LoopbackCallback
   :members: redirect_uri, login

.. autoclass:: aiohttp_tiny_mcp.AuthorizationRequired

.. autoclass:: aiohttp_tiny_mcp.RegistrationRequired

.. autoclass:: aiohttp_tiny_mcp.OAuthError
```
