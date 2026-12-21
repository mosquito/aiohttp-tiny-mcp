"""Run the official MCP conformance suite against a local server."""

import argparse
import asyncio
import base64
import io
import wave
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from aiohttp_tiny_mcp import (
    AudioContent,
    CallToolResult,
    EmbeddedResource,
    Exchange,
    ImageContent,
    NeedInput,
    PromptMessage,
    Registry,
    TaskHandle,
    TaskMaybe,
    TextContent,
    TextResourceContents,
    elicit,
)
from aiohttp_tiny_mcp.extensions.tasks import Tasks
from aiohttp_tiny_mcp.protocol.models import CompleteParams
from aiohttp_tiny_mcp.storage.hub import NOTIFICATIONS, topic
from aiohttp_tiny_mcp.testing import serving

registry = Registry("conformance", "1", extensions=[Tasks()])
image = ImageContent(
    mime_type="image/png",
    data="iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
)
embedded = EmbeddedResource(
    resource=TextResourceContents(
        uri="test://embedded-resource", mime_type="text/plain", text="Embedded text."
    )
)


class Empty(BaseModel):
    pass


class Label(BaseModel):
    name: str


class Compute(BaseModel):
    seconds: int
    label: str


@registry.tool
async def greet(args: Label):
    """Exercise greet."""
    return f"Hello, {args.name}!"


@registry.tool
async def slow_compute(args: Compute, ex: Exchange) -> TaskMaybe[str]:
    if not ex.can_create_task:
        return args.label
    return await ex.create_task(asyncio.sleep(args.seconds, result=args.label))


@registry.tool
async def confirm_delete(args: Empty, ex: Exchange) -> TaskHandle[bool]:
    """Ask for confirmation during the task."""

    async def work(job):
        return (await job.ask("confirm", elicit("Delete the file?"))).accepted

    return await ex.create_task(work)


@registry.tool
async def multi_input(args: Empty, ex: Exchange) -> TaskHandle[list[bool]]:
    """Ask two questions in parallel."""

    async def work(job):
        answers = await asyncio.gather(
            job.ask("first", elicit("Continue?")), job.ask("second", elicit("Save?"))
        )
        return [answer.accepted for answer in answers]

    return await ex.create_task(work)


@registry.tool
async def failing_job(args: Empty, ex: Exchange) -> TaskHandle[str]:
    """Return a tool error as the task result."""
    return await ex.create_task(asyncio.sleep(0, result=CallToolResult.failure("Task failed.")))


@registry.tool
async def protocol_error_job(args: Empty, ex: Exchange) -> TaskHandle[str]:
    """End the task with a protocol error."""
    handle = await ex.create_task_handle()
    await registry.tasks.set_error(handle.task_id, "Task failed.")
    return handle


@registry.tool
async def test_simple_text(args: Empty):
    """Exercise simple text."""
    return "This is a simple text response for testing."


@registry.tool
async def test_image_content(args: Empty):
    """Exercise image content."""
    return CallToolResult(content=[image])


@registry.tool
async def test_audio_content(args: Empty):
    """Exercise audio content."""
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 1, 8000, 0, "NONE", ""))
        stream.writeframes(bytes(80))
    audio = AudioContent(mime_type="audio/wav", data=base64.b64encode(data.getvalue()).decode())
    return CallToolResult(content=[audio])


@registry.tool
async def test_embedded_resource(args: Empty):
    """Exercise embedded resource."""
    return CallToolResult(content=[embedded])


@registry.tool
async def test_multiple_content_types(args: Empty):
    """Exercise multiple content types."""
    return CallToolResult(content=[TextContent(text="Image and resource"), image, embedded])


@registry.tool(streaming=True)
async def test_tool_with_logging(args: Empty, ex: Exchange):
    """Exercise tool with logging."""
    for message in ("Start", "Process", "Finish"):
        await ex.log("info", message)
    return "Done"


@registry.tool(streaming=True)
async def test_tool_with_progress(args: Empty, ex: Exchange):
    """Exercise tool with progress."""
    for step in (0, 50, 100):
        await ex.progress(step, 100, f"Step {step}")
    return str(ex.progress_token)


@registry.tool
async def test_error_handling(args: Empty):
    """Exercise error handling."""
    return CallToolResult.failure("Test error.")


class Address(BaseModel):
    model_config = ConfigDict(json_schema_extra={"$anchor": "addressDef"})
    street: str
    city: str


class Contact(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "allOf": [{"anyOf": [{"required": ["phone"]}, {"required": ["email"]}]}],
            "if": {
                "properties": {"contactMethod": {"const": "phone"}},
                "required": ["contactMethod"],
            },
            "then": {"required": ["phone"]},
            "else": {"required": ["email"]},
        },
    )
    address: Address | None = None
    name: str = ""
    contactMethod: str = ""
    email: str = ""
    phone: str = ""


@registry.tool
async def json_schema_2020_12_tool(args: Contact):
    """Exercise json schema 2020 12 tool."""
    return args.model_dump()


class Prompt(BaseModel):
    prompt: str = "What is the capital of France?"


@registry.tool
async def test_sampling(args: Prompt, ex: Exchange):
    """Exercise sampling."""
    result = await ex.completion(
        key="sample_request",
        messages=[{"role": "user", "content": {"type": "text", "text": args.prompt}}],
        max_tokens=50,
    )
    return result.model_dump_json()


class Question(BaseModel):
    message: str = "Enter a response."


async def form(ex, properties, message="Enter the values.", key="form"):
    answer = await ex.ask(
        key, elicit(message, {"type": "object", "properties": properties, "required": []})
    )
    return f"action={answer.action}, content={answer.content}"


@registry.tool
async def test_elicitation(args: Question, ex: Exchange):
    """Exercise elicitation."""
    return await form(ex, {"response": {"type": "string"}}, args.message)


@registry.tool
async def test_elicitation_sep1034_defaults(args: Empty, ex: Exchange):
    """Exercise elicitation sep1034 defaults."""
    return await form(
        ex,
        {
            "name": {"type": "string", "default": "John Doe"},
            "age": {"type": "integer", "default": 30},
            "score": {"type": "number", "default": 95.5},
            "verified": {"type": "boolean", "default": True},
            "status": {
                "type": "string",
                "enum": ["active", "inactive", "pending"],
                "default": "active",
            },
        },
    )


@registry.tool
async def test_elicitation_sep1330_enums(args: Empty, ex: Exchange):
    """Exercise elicitation sep1330 enums."""
    plain = {"type": "string", "enum": ["option1", "option2", "option3"]}
    titles = [{"const": f"value{i}", "title": f"Option {i}"} for i in range(1, 4)]
    multi = {"type": "array", "minItems": 1, "maxItems": 3}
    return await form(
        ex,
        {
            "untitledSingle": plain,
            "titledSingle": {"type": "string", "oneOf": titles},
            "legacyEnum": {**plain, "enumNames": ["One", "Two", "Three"]},
            "untitledMulti": {**multi, "items": plain},
            "titledMulti": {**multi, "items": {"anyOf": titles}},
        },
    )


registry.tool(test_sampling, name="test_input_required_result_sampling")
registry.tool(test_sampling, name="test_missing_capability")
registry.tool(test_tool_with_logging, name="test_logging_tool", streaming=True)
registry.tool(test_elicitation, name="test_streaming_elicitation", streaming=True)


@registry.tool
async def test_input_required_result_capabilities(args: Empty, ex: Exchange):
    """Exercise input required result capabilities."""
    if ex.can_complete:
        return await test_sampling(Prompt(), ex)
    if ex.can_ask:
        return await test_elicitation(Question(), ex)
    return "No input channel."


@registry.tool
async def test_input_required_result_multiple_inputs(args: Empty, ex: Exchange):
    """Exercise input required result multiple inputs."""
    if not ex.answers:
        raise NeedInput(
            {
                "user_name": elicit("Name?"),
                "greeting": {
                    "method": "sampling/createMessage",
                    "params": {
                        "maxTokens": 32,
                        "messages": [
                            {"role": "user", "content": {"type": "text", "text": "Say hello."}}
                        ],
                    },
                },
            },
            state=1,
        )
    return ex.answers


@registry.tool
async def test_trigger_tool_change(args: Empty):
    """Exercise trigger tool change."""
    await registry.hub.publish(
        topic(NOTIFICATIONS),
        {"jsonrpc": "2.0", "method": "notifications/tools/list_changed", "params": {}},
    )
    return "Done"


@registry.tool
async def test_trigger_prompt_change(args: Empty):
    """Exercise trigger prompt change."""
    await registry.hub.publish(
        topic(NOTIFICATIONS),
        {"jsonrpc": "2.0", "method": "notifications/prompts/list_changed", "params": {}},
    )
    return "Done"


@registry.tool
async def test_input_required_result_elicitation(args: Empty, ex: Exchange):
    """Exercise input required result elicitation."""
    return await form(ex, {"name": {"type": "string"}}, key="user_name")


@registry.tool
async def test_input_required_result_request_state(args: Empty, ex: Exchange):
    """Exercise input required result request state."""
    if not ex.answered("confirm"):
        raise NeedInput({"confirm": elicit("Confirm?")}, state="state-ok")
    return ex.state


registry.tool(
    test_input_required_result_request_state, name="test_input_required_result_tampered_state"
)


@registry.tool
async def test_input_required_result_multi_round(args: Empty, ex: Exchange):
    """Exercise input required result multi round."""
    if ex.state is None:
        raise NeedInput({"step1": elicit("Name?")}, state=1)
    if not ex.answered("step2"):
        raise NeedInput({"step2": elicit("Color?")}, state=ex.answers["step1"])
    return [ex.state, ex.answers]


@registry.prompt
async def test_input_required_result_prompt(args: Empty, ex: Exchange):
    """Exercise input required result prompt."""
    return await form(ex, {"context": {"type": "string"}}, key="user_context")


@registry.resource("test://static-text", mime_type="text/plain")
async def text(args: Empty):
    return "This is the content of the static text resource."


registry.resource("test://watched-resource", text, name="watched")


@registry.resource("test://static-binary", mime_type="image/png")
async def binary(args: Empty):
    return base64.b64decode(image.data)


class Template(BaseModel):
    id: str


@registry.resource("test://template/{id}/data", mime_type="application/json")
async def template(args: Template):
    return {"id": args.id, "templateTest": True}


@registry.prompt
async def test_simple_prompt(args: Empty):
    """Exercise simple prompt."""
    return "This is a simple prompt for testing."


class Arguments(BaseModel):
    arg1: str
    arg2: str


@registry.prompt
async def test_prompt_with_arguments(args: Arguments):
    """Exercise prompt with arguments."""
    return f"Prompt with arguments: arg1='{args.arg1}', arg2='{args.arg2}'"


class Resource(BaseModel):
    resourceUri: str


@registry.prompt
async def test_prompt_with_embedded_resource(args: Resource):
    """Exercise prompt with embedded resource."""
    resource = TextResourceContents(uri=args.resourceUri, text="Embedded text.")
    return [PromptMessage(role="user", content=EmbeddedResource(resource=resource))]


@registry.prompt
async def test_prompt_with_image(args: Empty):
    """Exercise prompt with image."""
    return [PromptMessage(role="user", content=image)]


@registry.completions
async def complete(args: CompleteParams):
    return [args.argument.value + "1"]


async def run(revision: str) -> int:
    async with serving(registry) as url:
        suite = await asyncio.create_subprocess_exec(
            "npx",
            "--yes",
            "@modelcontextprotocol/conformance@0.2.0",
            "server",
            "--url",
            url,
            "--spec-version",
            revision,
            "--expected-failures",
            Path(__file__).with_name(f"{revision}.yaml"),
            "--output-dir",
            Path("build/conformance") / revision,
        )
        try:
            return await suite.wait()
        finally:
            if suite.returncode is None:
                suite.terminate()
                await suite.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    revisions = sorted(path.stem for path in Path(__file__).parent.glob("*.yaml"))
    parser.add_argument("revision", choices=revisions)
    raise SystemExit(asyncio.run(run(parser.parse_args().revision)))
