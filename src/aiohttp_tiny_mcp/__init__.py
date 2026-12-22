"""Stateless remote MCP server: aiohttp + pydantic, nothing else."""

from __future__ import annotations

from .auth import (
    Authentication,
    Authorization,
    BasicAuth,
    Header,
    Principal,
    Query,
    Source,
    StaticBasicAuth,
    StaticVerifier,
    TokenVerifier,
    Unauthorized,
    principal_from_claims,
)
from .client.base import ClientError, ClientTask, CompletionProvider, Elicitor, TransportError
from .client.callback import OAuthCallback
from .client.http import Client
from .client.loopback import LoopbackCallback
from .client.oauth import AuthorizationRequired, OAuth, OAuthError, RegistrationRequired
from .client.stdio import StdioClient
from .extensions import Extension
from .icons import Icons
from .protocol.core import (
    Answer,
    AnswerAction,
    Failure,
    FailureKind,
    NeedInput,
    NeedsInput,
    Operation,
    Outcome,
    Value,
    elicit,
    elicit_accept,
    elicit_cancel,
    elicit_decline,
)
from .protocol.models import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    Completion,
    CompletionMessage,
    CompletionRequest,
    CompletionResult,
    EmbeddedResource,
    GetPromptResult,
    Hint,
    Icon,
    ImageContent,
    MethodFilter,
    Page,
    PromptMessage,
    ResourceLink,
    TaskHandle,
    TaskMaybe,
    TaskState,
    TaskStatus,
    TextContent,
    TextResourceContents,
    ToolResultContent,
    ToolUseContent,
)
from .protocol.schema import Text
from .protocol.selection import AdapterSet
from .server.caching import Cache, CacheHint
from .server.exchange import Exchange
from .server.http import Endpoint
from .server.middleware import Handler, Middleware
from .server.registry import Registry
from .server.request_state import RequestStates
from .server.sse import SseEndpoint
from .server.stdio import run_stdio, serve_stdio
from .server.task_records import TaskObserver
from .storage.hub import Hub, MemoryHub
from .storage.namespaces import namespace
from .storage.sessions import MemorySessionStore, SessionRecord, SessionStore
from .transport.sse import SSEResponse

__all__ = [
    "AdapterSet",
    "OAuth",
    "OAuthError",
    "OAuthCallback",
    "LoopbackCallback",
    "AuthorizationRequired",
    "RegistrationRequired",
    "Answer",
    "AnswerAction",
    "AudioContent",
    "Authentication",
    "Authorization",
    "BasicAuth",
    "BlobResourceContents",
    "Cache",
    "CacheHint",
    "CallToolResult",
    "Client",
    "ClientError",
    "ClientTask",
    "Completion",
    "CompletionMessage",
    "CompletionProvider",
    "CompletionRequest",
    "CompletionResult",
    "Elicitor",
    "EmbeddedResource",
    "Endpoint",
    "SSEResponse",
    "Exchange",
    "Extension",
    "Failure",
    "FailureKind",
    "GetPromptResult",
    "Handler",
    "Header",
    "Hint",
    "Icon",
    "Icons",
    "Hub",
    "ImageContent",
    "MemoryHub",
    "MemorySessionStore",
    "MethodFilter",
    "Middleware",
    "NeedInput",
    "NeedsInput",
    "Operation",
    "Outcome",
    "namespace",
    "Page",
    "PromptMessage",
    "Principal",
    "Query",
    "Source",
    "Registry",
    "SseEndpoint",
    "RequestStates",
    "ResourceLink",
    "SessionRecord",
    "SessionStore",
    "StdioClient",
    "StaticBasicAuth",
    "StaticVerifier",
    "TokenVerifier",
    "TaskHandle",
    "TaskMaybe",
    "TaskObserver",
    "TaskState",
    "TaskStatus",
    "Text",
    "TextContent",
    "TextResourceContents",
    "ToolResultContent",
    "ToolUseContent",
    "TransportError",
    "Unauthorized",
    "Value",
    "elicit",
    "elicit_accept",
    "elicit_cancel",
    "elicit_decline",
    "principal_from_claims",
    "run_stdio",
    "serve_stdio",
]
