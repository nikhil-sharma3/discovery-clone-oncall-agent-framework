"""Slack Formatting mixin."""

import re
from datetime import datetime, timezone

from src.agents.response_formatter import parse_response_envelope


class SlackFormattingMixin:
    @staticmethod
    def _needs_clarification(result: dict) -> bool:
        """Accept the query API's boolean flag and legacy status envelope."""
        return (
            result.get("needs_clarification") is True
            or result.get("status") == "needs_clarification"
        )

    @staticmethod
    def _prepend_slack_response_format(query: str) -> str:
        return f"Reply concisely in Slack mrkdwn, without tables. Preserve source links and material limitations.\n\n{query}"

    @staticmethod
    def _prepend_current_time(query: str, event_ts: str) -> str:
        try:
            sent_at = datetime.fromtimestamp(float(event_ts), tz=timezone.utc)
        except (ValueError, TypeError):
            sent_at = datetime.now(timezone.utc)
        current_time = sent_at.isoformat(timespec="seconds")
        return (
            f"Current time: {current_time}. Use this as the reference for all "
            f"relative time calculations, not a historical cutoff. Live reads made "
            f"during this investigation are current evidence.\n\n{query}"
        )

    def _format_response(self, result: dict) -> str:
        response = result.get("response", "No response")
        envelope = (
            parse_response_envelope(response) if isinstance(response, str) else None
        )
        if envelope and envelope["draft"].strip():
            response = envelope["draft"].strip()
        if SlackFormattingMixin._needs_clarification(result):
            return (
                result.get("question") or response or "Which agent should handle this?"
            )
        return self._markdown_to_mrkdwn(response)

    @staticmethod
    def _split_markdown_table_row(line: str) -> list[str]:
        line = line.strip()
        if line.startswith(r"\|"):
            line = line[2:]
        elif line.startswith("|"):
            line = line[1:]
        if line.endswith("|"):
            line = line[:-1]
        escaped_pipe = "\x00"
        line = line.replace(r"\|", escaped_pipe)
        return [cell.replace(escaped_pipe, "|").strip() for cell in line.split("|")]

    @classmethod
    def _markdown_tables_to_slack_text(cls, text: str) -> str:  # noqa: C901 - converts arbitrary Markdown table layouts
        lines: list[str] = []
        for source_line in text.split("\n"):
            if re.search(r"\|\s*:?-{3,}", source_line):
                source_line = re.sub(r"\|\s+\|", "|\n|", source_line)
            lines.extend(source_line.split("\n"))
        output: list[str] = []
        index = 0
        in_code_block = False
        while index < len(lines):
            line = lines[index]
            if line.lstrip().startswith("```"):
                in_code_block = not in_code_block
                output.append(line)
                index += 1
                continue

            if (
                not in_code_block
                and index + 1 < len(lines)
                and "|" in line
                and re.fullmatch(
                    r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*",
                    lines[index + 1],
                )
            ):
                headers = cls._split_markdown_table_row(line)
                index += 2  # Skip the Markdown separator row.
                rows: list[list[str]] = []
                while (
                    index < len(lines) and "|" in lines[index] and lines[index].strip()
                ):
                    rows.append(cls._split_markdown_table_row(lines[index]))
                    index += 1

                for row in rows:
                    title = row[0] if row else ""
                    fields = []
                    for column, value in enumerate(row[1:], start=1):
                        if not value:
                            continue
                        label = (
                            headers[column]
                            if column < len(headers)
                            else f"Column {column + 1}"
                        )
                        fields.append(f"  • *{label}:* {value}")
                    if fields:
                        output.append("\n".join([f"• *{title}*", *fields]))
                    elif title:
                        output.append(f"• {title}")
                continue

            output.append(line)
            index += 1
        return "\n".join(output)

    @staticmethod
    def _clarification_blocks(result: dict, clarification_id: str) -> list[dict]:
        question = (
            result.get("question")
            or result.get("response")
            or "Which agent should handle this?"
        )
        options = result.get("options") or [
            {"key": "core", "label": "CORE"},
        ]
        elements = [
            {
                "type": "button",
                "text": {
                    "type": "plain_text",
                    "text": str(opt.get("label") or opt.get("key") or "Option"),
                    "emoji": True,
                },
                "action_id": f"clarify_{opt['key']}",
                "value": clarification_id,
            }
            for opt in options
            if opt.get("key")
        ]
        return [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": question},
            },
            {
                "type": "actions",
                "block_id": f"clarify_{clarification_id}",
                "elements": elements,
            },
        ]

    @staticmethod
    def _markdown_to_mrkdwn(text: str) -> str:
        if not text:
            return text

        text = SlackFormattingMixin._markdown_tables_to_slack_text(text)

        lines = text.split("\n")
        out: list[str] = []
        in_code_block = False
        for line in lines:
            stripped = line.lstrip()
            if stripped.startswith("```"):
                in_code_block = not in_code_block
                out.append(line)
                continue
            if in_code_block:
                out.append(line)
                continue

            m = re.match(r"^(\s*)#{1,6}\s+(.*)$", line)
            if m:
                out.append(f"{m.group(1)}*{m.group(2).strip()}*")
                continue

            line = re.sub(r"^(\s*)[-*]\s+", r"\1• ", line)
            out.append(line)

        text = "\n".join(out)

        links: list[str] = []

        def protect_link(match):
            url = match.group(2) or match.group(3)
            links.append(f"<{url}|{match.group(1)}>")
            return f"@@SLACKLINK{len(links) - 1}@@"

        text = re.sub(
            r"\[([^\]]+)\]\((?:<(https?://[^>\s]+)>|(https?://[^)\s]+))\)",
            protect_link,
            text,
        )
        text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
        text = re.sub(r"(?<!_)__(.+?)__(?!_)", r"*\1*", text)
        text = re.sub(
            r"@@SLACKLINK(\d+)@@", lambda match: links[int(match.group(1))], text
        )

        return text
