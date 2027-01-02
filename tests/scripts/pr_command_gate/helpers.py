from scripts.pr_command_gate.models import GitHubContext


def sample_ctx() -> GitHubContext:
    return GitHubContext(
        repo="nathanchica/grouchibot",
        token="ghs_test_token",
        api_url="https://api.github.com",
        server_url="https://github.com",
        sha="92afe8a111111111111111111111111111111111",
        run_id="987654321",
        run_number="42",
        run_attempt="1",
    )
