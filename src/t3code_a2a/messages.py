"""Reading A2A messages and turning them into a T3 prompt."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any

from a2a.types import Message, Part
from google.protobuf import json_format, struct_pb2

from .files import SavedFile, TaskFolder


class InputError(ValueError):
    """The message cannot be turned into a task (reported to the client)."""


@dataclass
class ParsedMessage:
    text: str = ""
    files: list[tuple[str | None, bytes, str | None]] = field(default_factory=list)
    urls: list[tuple[str, str | None, str | None]] = field(default_factory=list)
    data: list[Any] = field(default_factory=list)
    output_schema: dict[str, Any] | None = None
    model: str | None = None
    title: str | None = None
    answers: dict[str, Any] | None = None
    request_id: str | None = None


def struct_to_dict(value: Any) -> Any:
    if value is None:
        return None
    return json_format.MessageToDict(value)


def to_value(obj: Any) -> struct_pb2.Value:
    return json_format.ParseDict(obj, struct_pb2.Value())


def data_part(obj: Any, **kwargs: Any) -> Part:
    return Part(data=to_value(obj), **kwargs)


def parse_message(message: Message | None) -> ParsedMessage:
    out = ParsedMessage()
    if message is None:
        return out
    meta = struct_to_dict(message.metadata) if message.HasField("metadata") else {}
    texts: list[str] = []
    for part in message.parts:
        kind = part.WhichOneof("content")
        part_meta = struct_to_dict(part.metadata) if part.HasField("metadata") else {}
        if kind == "text":
            texts.append(part.text)
        elif kind == "raw":
            out.files.append((part.filename or None, part.raw, part.media_type or None))
        elif kind == "url":
            out.urls.append((part.url, part.filename or None, part.media_type or None))
        elif kind == "data":
            value = json_format.MessageToDict(part.data)
            if part_meta.get("kind") == "outputSchema":
                out.output_schema = _schema(value)
            elif isinstance(value, dict) and set(value) == {"outputSchema"}:
                out.output_schema = _schema(value["outputSchema"])
            elif (
                isinstance(value, dict)
                and "answers" in value
                and set(value)
                <= {
                    "answers",
                    "requestId",
                }
            ):
                out.answers = value["answers"]
                out.request_id = value.get("requestId")
            else:
                out.data.append(value)
    out.text = "\n\n".join(t for t in texts if t.strip())
    if "outputSchema" in meta:
        out.output_schema = _schema(meta["outputSchema"])
    out.model = meta.get("model") or None
    out.title = meta.get("title") or None
    if "answers" in meta:
        out.answers = meta["answers"]
        out.request_id = meta.get("requestId")
    return out


def _schema(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InputError("outputSchema must be a JSON Schema object")
    return value


DEFAULT_TEMPLATE = """$prefix$task

$attachments## Deliverables
Put every file you deliver into $output_dir (create it if it is missing). Every
file in that folder is sent back to the requester as a file artifact, so put
nothing else there. $output_note
End with a short summary of what you did."""

FOLLOW_UP_TEMPLATE = """$prefix$task

$attachments## Deliverables
Put the files for this request into $output_dir (create it if it is missing);
every file there is sent back to the requester. $output_note"""


def build_prompt(
    parsed: ParsedMessage,
    folder: TaskFolder,
    saved: list[SavedFile],
    *,
    prefix: str,
    template_file: Path | None,
    follow_up: bool,
) -> str:
    sections: list[str] = []
    if saved:
        lines = [f"Input files for this task are in {folder.input}:"]
        lines += [f"- {f.path} ({f.media_type}, {f.size} bytes)" for f in saved]
        sections.append("## Files\n" + "\n".join(lines))
    if parsed.urls:
        lines = ["The requester referenced these URLs (not downloaded):"]
        lines += [f"- {u}" + (f" ({fn})" if fn else "") for u, fn, _ in parsed.urls]
        sections.append("## Links\n" + "\n".join(lines))
    if parsed.data:
        blobs = []
        for i, value in enumerate(parsed.data, 1):
            text = json.dumps(value, indent=2, ensure_ascii=False)
            if len(text) > 20000:
                saved_path = folder.save_input(f"data-{i}.json", text.encode(), "application/json")
                blobs.append(f"Data {i} is large; it is in {saved_path.path}.")
            else:
                blobs.append(f"```json\n{text}\n```")
        sections.append("## Data\n" + "\n\n".join(blobs))
    attachments = "".join(s + "\n\n" for s in sections)
    output_note = (
        "Also return the structured result the request asks for (its output schema)."
        if parsed.output_schema
        else ""
    )
    if template_file:
        template = Template(template_file.read_text())
    else:
        template = Template(FOLLOW_UP_TEMPLATE if follow_up else DEFAULT_TEMPLATE)
    task = parsed.text.strip() or "(The requester sent no text; see the files and data below.)"
    return template.safe_substitute(
        prefix=(prefix.rstrip() + "\n\n") if prefix.strip() else "",
        task=task,
        attachments=attachments,
        input_dir=str(folder.input),
        output_dir=str(folder.output),
        task_dir=str(folder.root),
        output_note=output_note,
        follow_up="yes" if follow_up else "no",
    ).strip()
