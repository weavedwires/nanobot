"""Provider error logging carries the upstream message, not just a status code."""

from nanobot.providers.base import LLMProvider, LLMResponse


def test_error_log_summary_includes_status_and_upstream_message() -> None:
    response = LLMResponse(
        content=(
            "Error: {\"error\":{\"param\":\"\",\"type\":\"invalid_request_error\","
            "\"code\":\"invalid_request_error\",\"message\":\"Upstream request failed: "
            "You have uploaded an unsupported image. Please make sure your image is "
            "valid and has one of the following formats: webp, png, jpeg, and gif.\"}}"
        ),
        finish_reason="error",
        error_status_code=400,
        error_type="invalid_request_error",
        error_code="invalid_request_error",
    )

    summary = LLMProvider._error_log_summary(response)

    assert summary.startswith("status=400 type=invalid_request_error code=invalid_request_error")
    assert "unsupported image" in summary
    assert "\n" not in summary


def test_error_log_summary_truncates_and_handles_empty_message() -> None:
    long_message = LLMResponse(
        content="x" * 1000,
        finish_reason="error",
        error_status_code=500,
    )
    assert len(LLMProvider._error_log_summary(long_message, limit=50)) == len("status=500 message=") + 50

    bare = LLMResponse(content=None, finish_reason="error", error_kind="timeout")
    assert LLMProvider._error_log_summary(bare) == "kind=timeout"
    assert LLMProvider._error_log_summary(LLMResponse(content="", finish_reason="error")) == "unknown error"
