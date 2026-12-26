"""Tests for the Bluesky feed agent."""

import asyncio
import pytest
from unittest.mock import Mock, patch
from bluesky_feed_agent.agent.graph import (
    _get_int_env,
    _invoke_llm,
    _normalize_summary,
    fetch_feed_node,
    format_feed_node,
)
from bluesky_feed_agent.agent import graph
from bluesky_feed_agent.states import BlueskyFeedState
from bluesky_feed_agent.tools import filter_posts, format_posts_for_llm


@pytest.fixture
def sample_posts():
    """Sample Bluesky posts for testing."""
    return [
        {
            "uri": "at://did:plc:123/app.bsky.feed.post/abc123",
            "cid": "abc123",
            "author": "user1.bsky.social",
            "display_name": "User One",
            "text": "Hello everyone! This is my first post.",
            "created_at": "2024-02-23T10:00:00.000Z",
            "like_count": 42,
            "reply_count": 5,
            "repost_count": 3,
        },
        {
            "uri": "at://did:plc:456/app.bsky.feed.post/def456",
            "cid": "def456",
            "author": "user2.bsky.social",
            "display_name": "User Two",
            "text": "Check out this interesting article about AI!",
            "created_at": "2024-02-23T11:00:00.000Z",
            "like_count": 120,
            "reply_count": 15,
            "repost_count": 45,
        },
    ]


def test_format_posts_for_llm(sample_posts):
    """Test formatting posts for LLM."""
    formatted = format_posts_for_llm(sample_posts)

    assert "Bluesky Feed Posts" in formatted
    assert "user1.bsky.social" in formatted
    assert "user2.bsky.social" in formatted
    assert "Hello everyone!" in formatted
    assert "Check out this interesting article" in formatted
    assert "Likes: 42" in formatted
    assert "Likes: 120" in formatted


def test_format_empty_posts():
    """Test formatting empty posts list."""
    formatted = format_posts_for_llm([])
    assert "No posts found" in formatted


def test_filter_removes_short_posts():
    """Test that very short posts are filtered out."""
    posts = [
        {"text": "Hi", "author": "a", "like_count": 0, "reply_count": 0, "repost_count": 0},
        {"text": "This is a sufficiently long post for testing purposes.", "author": "b",
         "display_name": "B User", "like_count": 1, "reply_count": 0, "repost_count": 0},
    ]
    result = filter_posts(posts)
    assert len(result) == 1
    assert result[0]["author"] == "b"


def test_filter_removes_duplicates():
    """Test near-duplicate detection."""
    posts = [
        {"text": "This is a great day for open source software development",
         "author": "a", "like_count": 1, "reply_count": 0, "repost_count": 0},
        {"text": "This is a great day for open source software development!",
         "author": "b", "like_count": 2, "reply_count": 0, "repost_count": 0},
    ]
    result = filter_posts(posts)
    assert len(result) == 1


def test_bluesky_feed_state():
    """Test BlueskyFeedState initialization."""
    state = BlueskyFeedState(user_handle="test.user")

    assert state.user_handle == "test.user"
    assert state.posts == []
    assert state.summary is None
    assert state.error is None
    assert state.post_count == 0


def test_bluesky_feed_state_with_posts(sample_posts):
    """Test BlueskyFeedState with posts."""
    state = BlueskyFeedState(posts=sample_posts)

    assert len(state.posts) == 2
    assert state.posts[0]["author"] == "user1.bsky.social"


def test_normalize_summary_from_list_like_llm_response():
    """List-like LLM content should be flattened into a single summary string."""
    value = ["This is a summary.", "This is more context."]

    assert _normalize_summary(value) == "This is a summary.\nThis is more context."


def test_get_int_env_uses_and_bounds_configured_values(monkeypatch):
    monkeypatch.setenv("POST_LIMIT", "250")
    assert _get_int_env("POST_LIMIT", 100, 1, 100) == 100

    monkeypatch.setenv("POST_LIMIT", "not-a-number")
    assert _get_int_env("POST_LIMIT", 100, 1, 100) == 100


def test_fetch_feed_uses_broad_defaults(monkeypatch):
    class FakeClient:
        def __init__(self, username, password):
            pass

        def get_home_feed(self, **kwargs):
            assert kwargs == {
                "limit": 100,
                "sort_by_likes": True,
                "filter_replies": True,
                "min_likes": 10,
            }
            return [{"text": "A sufficiently detailed post from the broad feed."}]

    monkeypatch.delenv("POST_LIMIT", raising=False)
    monkeypatch.delenv("MIN_LIKES", raising=False)
    monkeypatch.setattr(graph, "get_bluesky_credentials", lambda: ("user", "pass"))
    monkeypatch.setattr(graph, "BlueskyClient", FakeClient)

    state = fetch_feed_node(BlueskyFeedState())

    assert state.post_count == 1
    assert len(state.posts) == 1
    assert state.error is None


def test_format_feed_preserves_count_after_pruning(sample_posts):
    state = BlueskyFeedState(posts=sample_posts, post_count=len(sample_posts))

    result = format_feed_node(state)

    assert result.posts == []
    assert result.post_count == 2


def test_llm_invocation_retries_once(monkeypatch):
    """Gemini failures should produce one initial call and one retry."""
    calls = 0
    response = type("Response", (), {"content": "summary"})()

    class FakeLLM:
        async def ainvoke(self, _messages):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("429 RESOURCE_EXHAUSTED")
            return response

    monkeypatch.setattr(graph, "_get_llm", lambda _model=None: FakeLLM())

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    result = asyncio.run(_invoke_llm([]))

    assert result is response
    assert calls == 2


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
