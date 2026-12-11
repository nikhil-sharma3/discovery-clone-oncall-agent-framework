"""Conservative, model-free replies to pure social messages."""

import re

SLACK_RESPONSE_STYLE = (
    "Write a clear Slack reply in plain, direct language. Start with the answer. "
    "Use short sentences and short paragraphs; briefly explain technical terms. "
    "Use bullets when listing several findings or details needed from the user. "
    "Separate confirmed facts from what remains unknown, and ask only for the specific "
    "information needed next. Preserve useful links and important caveats. Use Slack "
    "mrkdwn, not tables.\n\n"
)

_SLACK_STYLE = SLACK_RESPONSE_STYLE


def current_user_text(query: str) -> str:
    text = (query or "").strip()
    for _ in range(3):
        text = text.removeprefix(_SLACK_STYLE)
        text = re.sub(
            r"^Current time: [^\n]+Use this as the reference[^\n]+\n\n", "", text
        )
        if (
            text.startswith("You are continuing a thread conversation.")
            and text.count("## Current question\n") == 1
        ):
            text = text.rsplit("## Current question\n", 1)[1]
        text = text.strip()
    return text


def social_reply(query: str) -> str | None:
    text = " ".join(re.findall(r"[a-z0-9]+", current_user_text(query).casefold()))
    if re.fullmatch(
        r"(hi|hello|hey|good morning|good afternoon|good evening)( there| team)?", text
    ):
        return "Hi! How can I help?"
    if re.fullmatch(
        r"(?:(?:great|awesome|perfect|cool) )?(?:thanks|thank you|thx|ty|much appreciated|cheers)"
        r"(?: a lot| very much| so much)?",
        text,
    ):
        return "You're welcome!"
    # Confirmations, requests, ambiguous short replies and mixed messages need context.
    return None
