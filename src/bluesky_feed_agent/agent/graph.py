"""LangGraph agent for Bluesky feed summarization."""

import asyncio
import os
from typing import Any, Dict, Optional

from langchain_core.messages import HumanMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from langgraph.graph import END, StateGraph

from bluesky_feed_agent.config import (
    CHUNK_SIZE,
    DEFAULT_LLM_MODEL,
    DEFAULT_MIN_LIKES,
    DEFAULT_POST_LIMIT,
    DEFAULT_TEMPERATURE,
    LLM_FALLBACK_MODELS,
    LLM_TIMEOUT,
    MAX_POST_LIMIT,
    logger,
)
from bluesky_feed_agent.prompts import get_chunk_merge_prompt, get_summary_prompt
from bluesky_feed_agent.states import BlueskyFeedState
from bluesky_feed_agent.tools import BlueskyClient, format_posts_for_llm
from bluesky_feed_agent.utils import (
    generate_summary_audio,
    get_bluesky_credentials,
    get_openai_api_key,
    send_summary_email_oauth,
    send_summary_to_telegram,
)

# ── Constants ──────────────────────────────────────────────────────────
SEPARATOR_THRESHOLD = 10  # Minimum separator line length
# Response keys
RESP_POSTS = "posts"
RESP_POST_COUNT = "post_count"
RESP_RAW_FEED = "raw_feed"
RESP_SUMMARY = "summary"
RESP_ERROR = "error"
RESP_AUDIO_PATH = "audio_path"
RESP_EMAIL_STATUS = "email_status"
RESP_TELEGRAM_STATUS = "telegram_status"


# ── Helper: LLM singleton ───────────────────────────────────────────────
_llm_instances: dict[str, ChatGoogleGenerativeAI] = {}


def _get_llm(model: str | None = None) -> ChatGoogleGenerativeAI:
    """Return a cached LLM instance for the requested model."""
    selected_model = model or os.getenv("LLM_MODEL", "").strip() or DEFAULT_LLM_MODEL
    if selected_model not in _llm_instances:
        api_key = get_openai_api_key()
        temperature = float(os.getenv("LLM_TEMPERATURE", str(DEFAULT_TEMPERATURE)))
        logger.info("Using LLM model: %s", selected_model)
        _llm_instances[selected_model] = ChatGoogleGenerativeAI(
            model=selected_model,
            temperature=temperature,
            google_api_key=api_key,
            max_retries=1,
        )
    return _llm_instances[selected_model]


_RETRYABLE_CODES = ("503", "429", "UNAVAILABLE", "rate limit", "quota")


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    msg = str(exc).lower()
    return any(code.lower() in msg for code in _RETRYABLE_CODES)


async def _invoke_llm(messages: list[HumanMessage]) -> Any:
    """Invoke one model, then fall back when capacity or availability fails."""
    configured_primary = os.getenv("LLM_MODEL", "").strip() or DEFAULT_LLM_MODEL
    configured_fallbacks = [
        item.strip()
        for item in os.getenv("LLM_FALLBACK_MODELS", "").split(",")
        if item.strip()
    ]
    models = [configured_primary]
    models.extend(configured_fallbacks or list(LLM_FALLBACK_MODELS))
    models = list(dict.fromkeys(models))

    last_error: Exception | None = None
    for model_index, model in enumerate(models):
        try:
            llm = _get_llm(model)
            return await asyncio.wait_for(llm.ainvoke(messages), timeout=LLM_TIMEOUT)
        except Exception as exc:
            # asyncio.TimeoutError stringifies to "" — make it explicit.
            if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) and not str(exc):
                exc = TimeoutError(f"LLM request timed out after {LLM_TIMEOUT}s")
            last_error = exc
            msg = str(exc).lower()
            availability_error = (
                _is_retryable(exc)
                or "not_found" in msg
                or "404" in msg
            )
            if not availability_error:
                raise exc
            if model_index == len(models) - 1:
                raise exc
            logger.warning(
                "_invoke_llm: model %s failed (%s). Falling back to %s...",
                model,
                exc,
                models[model_index + 1],
            )
            await asyncio.sleep(2)
    raise last_error or RuntimeError("LLM invocation failed")


# ── Graph nodes ──────────────────────────────────────────────────────────

def _get_int_env(name: str, default: int, minimum: int, maximum: int) -> int:
    """Read a bounded integer environment setting."""
    raw_value = os.getenv(name)
    if raw_value is None or not raw_value.strip():
        return default

    try:
        value = int(raw_value)
    except ValueError:
        logger.warning("Invalid %s=%r, using default %d", name, raw_value, default)
        return default

    bounded = min(max(value, minimum), maximum)
    if bounded != value:
        logger.warning(
            "%s=%d is outside %d-%d; using %d",
            name,
            value,
            minimum,
            maximum,
            bounded,
        )
    return bounded


def fetch_feed_node(state: BlueskyFeedState) -> BlueskyFeedState:
    """Fetch posts from Bluesky feed."""
    try:
        username, password = get_bluesky_credentials()

        limit = _get_int_env("POST_LIMIT", DEFAULT_POST_LIMIT, 1, MAX_POST_LIMIT)
        min_likes = _get_int_env("MIN_LIKES", DEFAULT_MIN_LIKES, 0, 1_000_000)

        client = BlueskyClient(username=username, password=password)

        if state.user_handle:
            posts = client.get_user_feed(
                state.user_handle, limit=limit, sort_by_likes=True,
            )
        else:
            posts = client.get_home_feed(
                limit=limit,
                sort_by_likes=True,
                filter_replies=True,
                min_likes=min_likes,
            )

        state.posts = posts
        state.post_count = len(posts)
        logger.info(
            "fetch_feed_node: %d posts loaded (limit=%d, min_likes=%d)",
            len(posts),
            limit,
            min_likes,
        )
        return state

    except Exception as e:
        logger.error("fetch_feed_node failed: %s", e)
        state.error = f"Failed to fetch feed: {e}"
        return state


def format_feed_node(state: BlueskyFeedState) -> BlueskyFeedState:
    """Format (and filter / deduplicate) posts for LLM processing."""
    try:
        state.raw_feed_text = format_posts_for_llm(state.posts)
        # ── state pruning: drop raw post dicts before the LLM step ──
        state.posts = []
        logger.info(
            "format_feed_node: formatted text length = %d chars",
            len(state.raw_feed_text),
        )
        return state
    except Exception as e:
        logger.error("format_feed_node failed: %s", e)
        state.error = f"Failed to format feed: {e}"
        return state


async def summarize_feed_node(state: BlueskyFeedState) -> BlueskyFeedState:
    """Generate summary of feed using LLM, with parallel chunking for very large feeds.

    Strategy:
    - If the feed fits within CHUNK_SIZE, perform a single-shot LLM call.
    - Otherwise, run chunk summarisation calls in parallel via `asyncio.gather`,
      then perform a single merge call.
    """
    try:
        if not state.raw_feed_text:
            state.error = "No feed content to summarize"
            return state

        # ── Chunking: split long feeds into batches ─────────────────
        lines = state.raw_feed_text.split("\n")
        # Each "post block" is delimited by the separator line
        post_blocks: list[str] = []
        current: list[str] = []
        for line in lines:
            current.append(line)
            if line.startswith("-" * 10):
                post_blocks.append("\n".join(current))
                current = []
        if current:
            post_blocks.append("\n".join(current))

        import datetime
        # Generate date header
        today_header = "**" + datetime.datetime.now().strftime('%A, %d %B %Y') + "**"
        feed_with_date = today_header + "\n" + state.raw_feed_text

        if len(post_blocks) <= CHUNK_SIZE:
            # Single-shot summarisation (use async LLM entrypoint)
            prompt = get_summary_prompt(feed_with_date)
            response = await _invoke_llm([HumanMessage(content=prompt)])
            state.summary = _normalize_summary(response.content)
        else:
            # Chunk → summarise each in parallel → merge
            logger.info(
                "Large feed (%d blocks) – chunking into batches of %d",
                len(post_blocks),
                CHUNK_SIZE,
            )

            # Build prompts for each chunk
            chunk_prompts = [
                get_summary_prompt(
                    "\n".join(post_blocks[start : start + CHUNK_SIZE])
                )
                for start in range(0, len(post_blocks), CHUNK_SIZE)
            ]

            # Invoke LLM on all chunks in parallel
            chunk_calls = [_invoke_llm([HumanMessage(content=p)]) for p in chunk_prompts]
            chunk_responses = await asyncio.gather(*chunk_calls)
            partial_summaries = [_normalize_summary(r.content) for r in chunk_responses]

            # Merge partial summaries with a single LLM call
            merge_prompt = get_chunk_merge_prompt(partial_summaries)
            merged = await _invoke_llm([HumanMessage(content=merge_prompt)])
            state.summary = _normalize_summary(merged.content)

        # ── state pruning: drop raw text after summarisation ─────────
        state.raw_feed_text = None
        logger.info("summarize_feed_node: summary generated (%d chars)", len(state.summary))
        return state

    except Exception as e:
        logger.error("summarize_feed_node failed: %s", e)
        state.error = f"Failed to generate summary: {e}"
        return state


def error_handler_node(state: BlueskyFeedState) -> BlueskyFeedState:
    """Log the error and pass state through."""
    logger.error("Pipeline error: %s", state.error)
    return state


def should_summarize(state: BlueskyFeedState) -> str:
    """Determine if summarization should proceed."""
    if state.error or not state.posts:
        return "error_handler"
    return "format_feed"


# ── Graph construction ───────────────────────────────────────────────────

def create_agent_graph() -> StateGraph:
    """Create the LangGraph workflow for feed summarization."""
    graph = StateGraph(BlueskyFeedState)

    graph.add_node("fetch_feed", fetch_feed_node)
    graph.add_node("format_feed", format_feed_node)
    graph.add_node("summarize", summarize_feed_node)
    graph.add_node("error_handler", error_handler_node)

    graph.set_entry_point("fetch_feed")
    graph.add_conditional_edges("fetch_feed", should_summarize)
    graph.add_edge("format_feed", "summarize")
    graph.add_edge("summarize", END)
    graph.add_edge("error_handler", END)

    return graph.compile()


# ── Async runner with parallel TTS + email + Telegram ────────────────────

async def run_feed_summary_agent(
    user_handle: Optional[str] = None,
) -> dict:
    """Run the feed summarization agent.

    Args:
        user_handle: Optional Bluesky user handle to summarize their feed

    Returns:
        Dictionary with posts, feed text, and summary
    """
    agent = create_agent_graph()

    initial_state = BlueskyFeedState(user_handle=user_handle or "")

    # Use the async invocation so async nodes (e.g. summarize_feed_node) run correctly
    result = await agent.ainvoke(initial_state)
    logger.info("Agent graph execution completed")

    # Build response dictionary from result
    response: Dict[str, Any] = _build_response(result)

    if response.get(RESP_SUMMARY) and not response.get(RESP_ERROR):
        # ── Parallel TTS + email ────────────────────────────────────
        audio_task = asyncio.create_task(_safe_tts(response[RESP_SUMMARY]))
        # Wait for audio first so we can attach it to the email
        audio_path, tts_error = await audio_task
        response[RESP_AUDIO_PATH] = audio_path
        if tts_error:
            response["tts_status"] = f"failed: {tts_error}"
        else:
            response["tts_status"] = "sent"

        # ── Send email (text only) and Telegram (MP3 only) in parallel ──
        email_task = asyncio.create_task(_safe_email(
            response[RESP_SUMMARY], user_handle or "", None,
        ))
        telegram_task = asyncio.create_task(_safe_telegram(
            response[RESP_SUMMARY], audio_path, tts_error,
        ))

        response[RESP_EMAIL_STATUS] = await email_task
        response[RESP_TELEGRAM_STATUS] = await telegram_task

        email_ok = response[RESP_EMAIL_STATUS] == "sent"
        telegram_ok = response[RESP_TELEGRAM_STATUS] == "sent"

        if email_ok and telegram_ok:
            logger.info("Email and Telegram notifications sent")
        else:
            if not email_ok:
                logger.error("Email notification failed: %s", response[RESP_EMAIL_STATUS])
            if not telegram_ok:
                logger.error("Telegram notification failed: %s", response[RESP_TELEGRAM_STATUS])

    return response


async def _safe_tts(summary: str) -> tuple[Optional[str], Optional[str]]:
    """Generate TTS audio, returning (audio_path, error_message)."""
    try:
        return await generate_summary_audio(summary), None
    except Exception as e:
        logger.error("TTS generation failed: %s", e)
        return None, str(e)


async def _safe_email(summary: str, user_handle: str, audio_path: Optional[str]) -> str:
    """Send email summary, returning status string instead of raising.
    
    Args:
        summary: Summary text to send
        user_handle: Bluesky user handle for email subject
        audio_path: Optional path to audio file (not used in email)
        
    Returns:
        Status string: "sent", "skipped", or error message
    """
    try:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, send_summary_email_oauth, summary, user_handle, audio_path,
        )
    except Exception as e:
        logger.error("Email send failed: %s", e)
        return f"failed: {e}"


async def _safe_telegram(
    summary: str, audio_path: Optional[str], tts_error: Optional[str] = None
) -> str:
    """Send to Telegram with MP3 audio, returning status string instead of raising.
    
    Args:
        summary: Summary text to extract thematic overview from
        audio_path: Path to MP3 audio file to send
        tts_error: Optional TTS error that occurred before audio generation
        
    Returns:
        Status string: "sent", "skipped", or error message
    """
    try:
        if not audio_path and tts_error:
            return f"skipped: TTS failed before Telegram send: {tts_error}"
        # Extract thematic overview (first sentence after date header)
        thematic_overview = _extract_thematic_overview(summary)
        return await send_summary_to_telegram(audio_path, thematic_overview)
    except Exception as e:
        logger.error("Telegram send failed: %s", e)
        return f"failed: {e}"


def _normalize_summary(value: Any) -> str:
    """Convert list/dict-like model payloads into a plain summary string."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        pieces: list[str] = []
        for item in value:
            normalized = _normalize_summary(item)
            if normalized:
                pieces.append(normalized)
        return "\n".join(pieces)
    if isinstance(value, tuple):
        return _normalize_summary(list(value))
    if isinstance(value, dict):
        for key in ("text", "content", "summary"):
            if key in value:
                return _normalize_summary(value[key])
        return str(value)
    return str(value)


def _build_response(result: Any) -> Dict[str, Any]:
    """Build response dictionary from agent result.
    
    Handles both dict and object return types from LangGraph.
    
    Args:
        result: Agent execution result (dict or BlueskyFeedState object)
        
    Returns:
        Normalized response dictionary
    """
    if isinstance(result, dict):
        summary = _normalize_summary(result.get("summary"))
        return {
            RESP_POSTS: result.get("posts"),
            RESP_POST_COUNT: result.get("post_count", len(result.get("posts") or [])),
            RESP_RAW_FEED: result.get("raw_feed_text"),
            RESP_SUMMARY: summary,
            RESP_ERROR: result.get("error"),
        }
    else:
        # Handle BlueskyFeedState object
        return {
            RESP_POSTS: result.posts,
            RESP_POST_COUNT: result.post_count,
            RESP_RAW_FEED: result.raw_feed_text,
            RESP_SUMMARY: _normalize_summary(result.summary),
            RESP_ERROR: result.error,
        }


def _extract_thematic_overview(summary: str) -> Optional[str]:
    """Extract thematic overview (first sentence) from summary.
    
    Args:
        summary: Full summary text
        
    Returns:
        First sentence after date header, or None if not found
    """
    summary_text = _normalize_summary(summary)
    lines = summary_text.split("\n")
    for line in lines:
        line = line.strip()
        if line and not line.startswith("**"):  # Skip date header
            return line
    return None
