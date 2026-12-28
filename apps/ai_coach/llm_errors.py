"""Classification of OpenAI SDK errors (spec 4.4)."""

import openai

INSUFFICIENT_QUOTA = "insufficient_quota"


def is_insufficient_quota(exc: BaseException) -> bool:
    """
    True when OpenAI refuses the call because the account's credit is spent.

    OpenAI answers HTTP 429 for both this and an ordinary rate limit; only the error
    code tells them apart. The SDK copies `error.code` of the response body to
    `APIError.code` (checked against openai==3.69.1).
    """
    return isinstance(exc, openai.RateLimitError) and exc.code == INSUFFICIENT_QUOTA
