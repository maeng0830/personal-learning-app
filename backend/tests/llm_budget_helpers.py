"""가짜 토큰 수·사용량으로 비용 원장과 복원을 검증합니다."""

from personal_learning_app.openai_request import InputCount, OpenAIPolicy, input_count_body
from personal_learning_app.openai_response import OpenAIAttempt, _usage


def budget_policy(purpose, output=4000):
    return OpenAIPolicy(
        model="gpt-6.2-sol",
        version=1,
        purpose=purpose,
        max_output_tokens=output,
        timeout_seconds=60,
    )


def policy_and_count(request, tokens=8000, output=4000):
    policy = budget_policy(request.purpose, output)
    body = input_count_body(policy, request)
    return policy, InputCount.from_response(
        body, b'{"object":"response.input_tokens","input_tokens":%d}' % tokens
    )


def receipt(**changes):
    usage = _usage(
        dict(
            input_tokens=6000,
            output_tokens=1500,
            input_tokens_details=dict(cached_tokens=1000, cache_write_tokens=2000),
        )
    )
    return OpenAIAttempt(
        **(
            dict(
                usage=usage,
                model="gpt-6.2-sol",
                service_tier="default",
                request_id="req_a",
                response_id="resp_a",
                http_status=200,
                cost_unconfirmed=False,
            )
            | changes
        )
    )
