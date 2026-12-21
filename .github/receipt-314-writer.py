#!/usr/bin/env python3
"""Issue one synthetic, scope-bound check receipt for trial 314.

The workflow supplies no request data. This writer accepts only the fixed sandbox
repository and reads the fixed PR/ref/file through GitHub's API. Its only write is
one check-run POST (when absent) followed by PATCH of that same check-run.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


API_ORIGIN = "https://api.github.com"
SERVER_ORIGIN = "https://github.com"
REPOSITORY = "jhw7500/jhw-pr-receipt-sandbox"
REPOSITORY_ID = 1505196194
BASE_REF = "main"
HEAD_REF = "trial/314-receipt"
REQUEST_ID = "314-01"
REVIEWER = "synthetic"
ROSTER = ("writer-1",)
CONSUMER = "jhw7500"
REQUEST_PATH = "docs/trials/request-314.md"
REQUEST_BYTES = (
    b"# Synthetic review request\n\n"
    b"request=314-01\n"
    b"reviewer=synthetic\n"
    b"slots=writer-1\n"
    b"input=CLEAN\n"
)
CHECK_NAME = "receipt-314/synthetic-clean"
CHECK_APP_ID = 15368
CHECK_APP_SLUG = "github-actions"
API_PREFIX = f"{API_ORIGIN}/repos/{REPOSITORY}"


class TrialError(RuntimeError):
    pass


def require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise TrialError(f"required environment variable is absent: {name}")
    return value


TOKEN = require_env("GH_TOKEN")


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))


def api(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    if (path and not path.startswith("/")) or "://" in path:
        raise TrialError("API path is not repository-relative")
    url = API_PREFIX + path
    if url != API_PREFIX and not url.startswith(API_PREFIX + "/"):
        raise TrialError("API URL escaped the fixed sandbox repository")
    data = None if body is None else canonical(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {TOKEN}",
            "User-Agent": "receipt-314-writer/1",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        # Do not echo response bodies: they are untrusted and unnecessary here.
        raise TrialError(f"GitHub API {method} failed with HTTP {exc.code} at {path}") from exc
    except urllib.error.URLError as exc:
        raise TrialError(f"GitHub API {method} transport failed at {path}") from exc


def parse_oid(value: Any, label: str) -> str:
    if not isinstance(value, str) or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
        raise TrialError(f"{label} is not a lowercase full Git object ID")
    return value


def find_single_pr() -> dict[str, Any]:
    query = urllib.parse.urlencode(
        {
            "state": "open",
            "base": BASE_REF,
            "head": f"jhw7500:{HEAD_REF}",
            "per_page": "100",
        }
    )
    pulls = api("GET", f"/pulls?{query}")
    if not isinstance(pulls, list) or len(pulls) != 1:
        count = len(pulls) if isinstance(pulls, list) else "non-list"
        raise TrialError(f"expected exactly one matching open PR; observed {count}")
    return pulls[0]


def pr_scope(pr: dict[str, Any], run_sha: str) -> tuple[int, str, str]:
    repo_id = pr.get("base", {}).get("repo", {}).get("id")
    repo_name = pr.get("base", {}).get("repo", {}).get("full_name")
    head_repo = pr.get("head", {}).get("repo", {}).get("full_name")
    if repo_id != REPOSITORY_ID or repo_name != REPOSITORY or head_repo != REPOSITORY:
        raise TrialError("PR repository identity is outside the approved sandbox")
    if pr.get("base", {}).get("ref") != BASE_REF or pr.get("head", {}).get("ref") != HEAD_REF:
        raise TrialError("PR refs do not match the fixed trial scope")
    number = pr.get("number")
    if not isinstance(number, int) or number <= 0:
        raise TrialError("PR number is invalid")
    base_oid = parse_oid(pr.get("base", {}).get("sha"), "base oid")
    head_oid = parse_oid(pr.get("head", {}).get("sha"), "head oid")
    if base_oid != run_sha:
        raise TrialError("workflow main SHA is not the PR base SHA")
    return number, base_oid, head_oid


def verify_repository() -> None:
    repo = api("GET", "")
    if repo.get("id") != REPOSITORY_ID or repo.get("full_name") != REPOSITORY:
        raise TrialError("repository numeric or full-name identity mismatch")


def verify_single_added_file(base_oid: str, head_oid: str) -> bytes:
    commit = api("GET", f"/git/commits/{head_oid}")
    parents = commit.get("parents")
    if not isinstance(parents, list) or [p.get("sha") for p in parents] != [base_oid]:
        raise TrialError("trial head is not exactly one commit whose sole parent is the run base")

    base_tree_oid = parse_oid(api("GET", f"/git/commits/{base_oid}").get("tree", {}).get("sha"), "base tree")
    head_tree_oid = parse_oid(commit.get("tree", {}).get("sha"), "head tree")
    base_tree = api("GET", f"/git/trees/{base_tree_oid}?recursive=1")
    head_tree = api("GET", f"/git/trees/{head_tree_oid}?recursive=1")
    if base_tree.get("truncated") or head_tree.get("truncated"):
        raise TrialError("recursive tree response was truncated")

    def entries(tree: dict[str, Any]) -> dict[str, tuple[Any, Any, Any]]:
        rows = tree.get("tree")
        if not isinstance(rows, list):
            raise TrialError("tree response is invalid")
        # Recursive Git trees include ancestor directory entries whose tree OIDs
        # necessarily change with a child. Compare tracked leaves, not directories.
        return {
            row["path"]: (row.get("mode"), row.get("type"), row.get("sha"))
            for row in rows
            if row.get("type") != "tree"
        }

    before = entries(base_tree)
    after = entries(head_tree)
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(path for path in set(before) & set(after) if before[path] != after[path])
    if added != [REQUEST_PATH] or removed or changed:
        raise TrialError("trial commit is not exactly one added path with no other tree changes")
    mode, kind, blob_oid = after[REQUEST_PATH]
    if mode != "100644" or kind != "blob":
        raise TrialError("trial request is not a regular tracked 100644 blob")
    blob = api("GET", f"/git/blobs/{parse_oid(blob_oid, 'request blob')}")
    if blob.get("encoding") != "base64" or not isinstance(blob.get("content"), str):
        raise TrialError("request blob is not base64 encoded")
    try:
        encoded_blob = "".join(blob["content"].split())
        content = base64.b64decode(encoded_blob, validate=True)
    except ValueError as exc:
        raise TrialError("request blob base64 is invalid") from exc
    if content != REQUEST_BYTES:
        raise TrialError("request blob bytes differ from the approved synthetic input")
    return content


def external_id(pr_number: int, base_oid: str, head_oid: str) -> str:
    scope = {
        "base": base_oid,
        "head": head_oid,
        "pr": pr_number,
        "repo": REPOSITORY,
        "repo_id": REPOSITORY_ID,
        "request": REQUEST_ID,
        "reviewer": REVIEWER,
    }
    return "receipt-314:" + hashlib.sha256(canonical(scope).encode("ascii")).hexdigest()


def assert_check_app(check: dict[str, Any]) -> None:
    app = check.get("app")
    if not isinstance(app, dict) or app.get("id") != CHECK_APP_ID or app.get("slug") != CHECK_APP_SLUG:
        raise TrialError("receipt check-run is not owned by the trusted GitHub Actions App")


def issuance_summary(generation: str) -> str:
    return (
        "Fixed closed roster: writer-1; request: 314-01; reviewer: synthetic; "
        f"generation: {generation}"
    )


def list_checks(head_oid: str) -> list[dict[str, Any]]:
    query = urllib.parse.urlencode({"check_name": CHECK_NAME, "filter": "all", "per_page": "100"})
    result = api("GET", f"/commits/{head_oid}/check-runs?{query}")
    checks = result.get("check_runs")
    total = result.get("total_count")
    if not isinstance(checks, list) or total != len(checks) or total > 100:
        raise TrialError("check-run enumeration is incomplete or invalid")
    exact = [check for check in checks if check.get("name") == CHECK_NAME]
    if len(exact) != len(checks):
        raise TrialError("GitHub check_name filtering returned an unexpected context")
    for check in exact:
        assert_check_app(check)
    return exact


def assert_same_scope(run_sha: str, pr_number: int, base_oid: str, head_oid: str) -> None:
    current = find_single_pr()
    current_number, current_base, current_head = pr_scope(current, run_sha)
    if (current_number, current_base, current_head) != (pr_number, base_oid, head_oid):
        raise TrialError("PR scope changed during receipt processing")


def evaluate(content: bytes) -> str:
    # The roster was fixed in the in-progress check before this function is called.
    if content != REQUEST_BYTES:
        return "REJECT"
    fields = {}
    for raw_line in content.decode("utf-8").splitlines()[2:]:
        key, separator, value = raw_line.partition("=")
        if separator != "=" or key in fields:
            return "REJECT"
        fields[key] = value
    expected = {
        "request": REQUEST_ID,
        "reviewer": REVIEWER,
        "slots": ",".join(ROSTER),
        "input": "CLEAN",
    }
    return "CLEAN" if fields == expected else "REJECT"


def receipt_document(
    check_id: int,
    pr_number: int,
    base_oid: str,
    head_oid: str,
    verdict: str,
) -> dict[str, Any]:
    return {
        "base": base_oid,
        "blocking_count": 0,
        "blocking_digest": "none",
        "budget_units": 1,
        "check_context": CHECK_NAME,
        "check_id": check_id,
        "consumer": CONSUMER,
        "generation": external_id(pr_number, base_oid, head_oid),
        "head": head_oid,
        "input_sha256": hashlib.sha256(REQUEST_BYTES).hexdigest(),
        "pr": pr_number,
        "repo": REPOSITORY,
        "repo_id": REPOSITORY_ID,
        "request": REQUEST_ID,
        "reviewer": REVIEWER,
        "roster": list(ROSTER),
        "schema": "receipt-314/v1",
        "verdict": verdict,
        "writer_count": len(ROSTER),
        "writer_slot": ROSTER[0],
    }


def output_text(receipt_json: str) -> str:
    return "receipt-json\n" + receipt_json


def set_outputs(check_id: int, receipt_json: str, reused: bool, prior: bool) -> None:
    output_path = require_env("GITHUB_OUTPUT")
    encoded = base64.b64encode(receipt_json.encode("utf-8")).decode("ascii")
    digest = hashlib.sha256(receipt_json.encode("utf-8")).hexdigest()
    with open(output_path, "a", encoding="utf-8") as stream:
        stream.write(f"run_id={require_env('GITHUB_RUN_ID')}\n")
        stream.write(f"check_id={check_id}\n")
        stream.write(f"reused_check={str(reused).lower()}\n")
        stream.write(f"prior_receipt={str(prior).lower()}\n")
        stream.write(f"receipt_sha256={digest}\n")
        stream.write(f"receipt_base64={encoded}\n")
        stream.write(f"consumer={CONSUMER}\n")
    print(f"::notice title=receipt-314::{receipt_json}")
    print(f"run_id={require_env('GITHUB_RUN_ID')} check_id={check_id} reused={str(reused).lower()} prior_receipt={str(prior).lower()}")


def validate_completed(check: dict[str, Any], expected_external_id: str, expected_receipt: str) -> None:
    expected_text = output_text(expected_receipt)
    assert_check_app(check)
    if check.get("external_id") != expected_external_id:
        raise TrialError("existing check-run external_id does not match the fixed scope")
    if check.get("status") != "completed" or check.get("conclusion") != "success":
        raise TrialError("existing check-run is not a successful completed receipt")
    if check.get("output", {}).get("title") != "Synthetic CLEAN receipt":
        raise TrialError("existing check-run title is not the normalized receipt title")
    if check.get("output", {}).get("summary") != "Deterministic result: CLEAN; consumer: jhw7500":
        raise TrialError("existing check-run summary is not normalized")
    if check.get("output", {}).get("text") != expected_text:
        raise TrialError("existing check-run receipt bytes are not normalized")


def main() -> None:
    if require_env("GITHUB_API_URL") != API_ORIGIN or require_env("GITHUB_SERVER_URL") != SERVER_ORIGIN:
        raise TrialError("GitHub origins are not the approved public endpoints")
    if require_env("GITHUB_REPOSITORY") != REPOSITORY or require_env("GITHUB_REF") != f"refs/heads/{BASE_REF}":
        raise TrialError("workflow repository or ref is outside the approved scope")
    run_sha = parse_oid(require_env("GITHUB_SHA"), "workflow sha")

    verify_repository()
    pr = find_single_pr()
    pr_number, base_oid, head_oid = pr_scope(pr, run_sha)
    content = verify_single_added_file(base_oid, head_oid)
    scope_external_id = external_id(pr_number, base_oid, head_oid)

    checks = list_checks(head_oid)
    if len(checks) > 1:
        raise TrialError("more than one exact receipt check-run exists; refusing to choose")

    reused = bool(checks)
    prior_receipt = False
    if checks:
        check = checks[0]
        check_id = check.get("id")
        if not isinstance(check_id, int) or check_id <= 0:
            raise TrialError("existing check-run ID is invalid")
        if check.get("external_id") != scope_external_id or check.get("head_sha") != head_oid:
            raise TrialError("existing check-run is bound to a different scope")
        if check.get("status") == "completed":
            receipt_json = canonical(receipt_document(check_id, pr_number, base_oid, head_oid, "CLEAN"))
            validate_completed(check, scope_external_id, receipt_json)
            assert_same_scope(run_sha, pr_number, base_oid, head_oid)
            prior_receipt = True
            set_outputs(check_id, receipt_json, reused=True, prior=True)
            return
        if check.get("status") not in {"queued", "in_progress"}:
            raise TrialError("existing check-run has an unsupported nonterminal status")
        issuance = check.get("output", {})
        if issuance.get("title") != "Synthetic receipt evaluation pending" or issuance.get("summary") != issuance_summary(scope_external_id):
            raise TrialError("existing nonterminal check-run lacks the fixed issuance roster")
    else:
        # Issuance check: B/H and singleton are re-read immediately before the sole POST.
        assert_same_scope(run_sha, pr_number, base_oid, head_oid)
        if list_checks(head_oid):
            raise TrialError("receipt check appeared during issuance; refusing to POST")
        try:
            check = api(
                "POST",
                "/check-runs",
                {
                    "name": CHECK_NAME,
                    "head_sha": head_oid,
                    "status": "in_progress",
                    "external_id": scope_external_id,
                    "output": {
                        "title": "Synthetic receipt evaluation pending",
                        "summary": issuance_summary(scope_external_id),
                    },
                },
            )
        except TrialError as exc:
            raise TrialError(
                "check-run POST did not return a confirmed response; do not retry POST in this run"
            ) from exc
        check_id = check.get("id")
        if not isinstance(check_id, int) or check_id <= 0:
            raise TrialError("created check-run did not return a valid real ID")
        assert_check_app(check)
        created = list_checks(head_oid)
        if len(created) != 1 or created[0].get("id") != check_id:
            raise TrialError("created check-run did not read back as the exact singleton")

    print(
        "issuance="
        + canonical(
            {
                "base": base_oid,
                "check_id": check_id,
                "generation": scope_external_id,
                "head": head_oid,
                "roster": list(ROSTER),
                "roster_closed": True,
                "singleton": True,
            }
        )
    )
    verdict = evaluate(content)
    receipt_json = canonical(receipt_document(check_id, pr_number, base_oid, head_oid, verdict))
    receipt_text = output_text(receipt_json)
    assert_same_scope(run_sha, pr_number, base_oid, head_oid)
    exact = list_checks(head_oid)
    if len(exact) != 1 or exact[0].get("id") != check_id:
        raise TrialError("receipt check-run is not the exact singleton before publication")

    conclusion = "success" if verdict == "CLEAN" and receipt_json else "failure"
    updated = api(
        "PATCH",
        f"/check-runs/{check_id}",
        {
            "status": "completed",
            "conclusion": conclusion,
            "output": {
                "title": f"Synthetic {verdict} receipt",
                "summary": f"Deterministic result: {verdict}; consumer: {CONSUMER}",
                "text": receipt_text,
            },
        },
    )
    if verdict != "CLEAN":
        raise TrialError("synthetic request did not deterministically evaluate to CLEAN")

    readback = api("GET", f"/check-runs/{check_id}")
    if updated.get("id") != check_id or readback.get("id") != check_id:
        raise TrialError("published check-run ID changed during read-back")
    assert_check_app(updated)
    validate_completed(readback, scope_external_id, receipt_json)
    assert_same_scope(run_sha, pr_number, base_oid, head_oid)
    final_checks = list_checks(head_oid)
    if len(final_checks) != 1 or final_checks[0].get("id") != check_id:
        raise TrialError("published receipt is not the exact singleton")
    set_outputs(check_id, receipt_json, reused=reused, prior=prior_receipt)


if __name__ == "__main__":
    try:
        main()
    except TrialError as exc:
        print(f"receipt-314 failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
