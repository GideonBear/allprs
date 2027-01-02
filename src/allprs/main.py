from __future__ import annotations

import argparse
import asyncio
import contextlib
import re
import subprocess
import sys
import webbrowser
from asyncio import Event, Future, Task
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal

from ghtoken import get_ghtoken
from githubkit import GitHub
from githubkit.exception import RequestFailed
from githubkit.retry import RETRY_DEFAULT, RetryChainDecision, RetryOption

from allprs import config
from allprs.config import pr_queries
from allprs.utils import (
    areadchar,
    clear,
    group_by,
    print_line,
    prompt,
)


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from githubkit.exception import GitHubException
    from githubkit_schemas.latest.models import (
        CheckRun,
        IssueSearchResultItem,
        PullRequest,
    )


NEW_COMMIT_TIMEOUT = timedelta(seconds=2)
PRE_COMMIT_CI_AUTOFIX_TIMEOUT = timedelta(seconds=10)
MAX_MERGE_405_RETRIES = 3
TRANSIENT_MERGE_405_MESSAGES = frozenset({
    "Base branch was modified. Review and try the merge again.",
    "Pull Request is not mergeable",
})


class Args(argparse.Namespace):
    urls_or_titles: list[str]


def parse_args() -> Args:
    parser = argparse.ArgumentParser("allprs")

    parser.add_argument(
        "urls_or_titles",
        nargs="*",
        type=str,
        help="When specified, ignore `pr_queries` and merge only these PRs. "
        "Specify URLs or a title substring.",
    )

    parser.add_argument(
        "--no-skip-fail",
        "-f",
        action="store_false",
        dest="skip_fail",
        help="Don't skip PRs with failing checks. You will see a warning when "
        "checks are failing.",
    )

    return parser.parse_args(namespace=Args())


def main() -> int:
    args = parse_args()
    runner = Runner(args)
    asyncio.run(runner.run())
    return runner.exit_code


@dataclass
class FullPr:
    pr: PullRequest
    diff: str
    status: tuple[str, str | None]


class Runner:
    def __init__(self, args: Args) -> None:
        self.args = args
        self.urls = None
        self.title = None
        if args.urls_or_titles:
            if all(s.startswith("https://github.com/") for s in args.urls_or_titles):
                self.urls = args.urls_or_titles
            else:
                if len(args.urls_or_titles) > 1:
                    # TODO(GideonBear): arbitrary restriction  # ruff:ignore[line-contains-todo, missing-todo-link]
                    print("Error: expected only one title to be specified")
                    sys.exit(2)
                # Must be one since it's not empty
                self.title = args.urls_or_titles[0]

        token = get_ghtoken()
        self.gh = GitHub(
            token,
            auto_retry=RetryChainDecision(RETRY_DEFAULT, retry_transient_merge_405),
        )
        self.queue: asyncio.Queue[
            list[
                tuple[
                    str,  # title
                    str,  # diff
                    Sequence[FullPr],
                ]
            ]
        ] = asyncio.Queue()
        self.follow_tasks: asyncio.TaskGroup
        self.merge_locks: defaultdict[tuple[str, str, str], asyncio.Lock] = defaultdict(
            asyncio.Lock
        )
        self.quit = Event()
        self.login = self.gh.rest.users.get_authenticated().parsed_data.login
        self.warnings: list[str] = []
        self.exit_code = 0

    async def run(self) -> None:
        async with asyncio.TaskGroup() as self.follow_tasks:
            ui_task = asyncio.create_task(self.ui())

            # We care about this task being lost if we quit,
            # so we need to cancel it (if we quit)
            queue_fill_task: Future[list[None]] | Task[object]
            if self.urls:
                queue_fill_task = asyncio.create_task(self.do_pr_urls(self.urls))
            else:
                queue_fill_task = asyncio.gather(*[
                    self.do_pr_query(pr_query_data) for pr_query_data in pr_queries
                ])
            # We don't care about this task being lost if we quit
            quit_task = asyncio.create_task(self.quit.wait())
            # If the queue is filled or the user wants to quit...
            await asyncio.wait(
                [queue_fill_task, quit_task], return_when=asyncio.FIRST_COMPLETED
            )
            if self.quit.is_set():
                queue_fill_task.cancel()
                # suppress traceback
                with contextlib.suppress(asyncio.CancelledError):
                    await queue_fill_task

            # We don't care about this task being lost if we quit
            queue_empty_task = asyncio.create_task(self.queue.join())
            # If the queue is empty or the user wants to quit...
            await asyncio.wait(
                [queue_empty_task, quit_task], return_when=asyncio.FIRST_COMPLETED
            )
            # Let the ui task know we're done (if the queue was empty)
            self.queue.shutdown()
            await ui_task

            print("Waiting for all tasks to complete...")

        for warning in self.warnings:
            print(f"WARNING: {warning}")

    async def do_pr_query(self, pr_query_data: dict[str, str]) -> None:
        pr_query = pr_query_data["query"]

        all_prs: Iterable[PullRequest] = await asyncio.gather(*[
            self.get_pr(pr)
            async for pr in self.gh.rest.paginate(
                self.gh.rest.search.async_issues_and_pull_requests,
                q=f"is:pr state:open {config.repo_query} {pr_query}",
                map_func=lambda r: r.parsed_data.items,
            )
        ])

        if "head_branch_regex" in pr_query_data:
            all_prs = (
                pr
                for pr in all_prs
                if re.match(pr_query_data["head_branch_regex"], pr.head.ref)
            )

        await self.do_pr_set(all_prs)

    async def do_pr_urls(self, urls: list[str]) -> None:
        all_prs = await asyncio.gather(*[self.get_pr_from_url(url) for url in urls])
        open_prs: list[PullRequest] = []
        for pr in all_prs:
            if pr.merged:
                self.warnings.append(f"Skipping already merged PR {pr.html_url}")
                continue
            open_prs.append(pr)

        await self.do_pr_set(open_prs)

    async def get_pr_from_url(self, url: str) -> PullRequest:
        url = url.removeprefix("https://github.com/")
        url, *_ = url.split("#", maxsplit=1)
        owner, repo, _pull, number, *_rest = url.split("/", maxsplit=4)
        return (
            await self.gh.rest.pulls.async_get(owner, repo, int(number))
        ).parsed_data

    async def do_pr_set(self, all_prs: Iterable[PullRequest]) -> None:
        title_groups = group_by(lambda x: x.title, all_prs)

        for title, title_prs in title_groups.items():
            # If we specified a title and it's not in here:
            if self.title and self.title not in title:
                continue  # Skip

            await self.do_title_group(title, title_prs)

    async def do_title_group(
        self, title: str, title_prs: Sequence[PullRequest]
    ) -> None:
        # Query the diff only after status checks are done, because new commits can get
        #  pushed by pre-commit.ci and similar
        status_results = await asyncio.gather(*[
            self.wait_for_status(pr) for pr in title_prs
        ])
        refreshed_prs = [pr for pr, _status in status_results]
        statuses = [status for _pr, status in status_results]

        diffs = await asyncio.gather(*map(self.get_diff, refreshed_prs))

        title_prs_full = map(FullPr, refreshed_prs, diffs, statuses, strict=True)
        diff_groups: dict[str, list[FullPr]] = group_by(
            lambda x: x.diff, title_prs_full
        )

        # Make sure to put an entire title group into the queue at once,
        # without any awaits in between
        self.queue.put_nowait([
            (title, diff, diff_prs) for diff, diff_prs in diff_groups.items()
        ])

    async def wait_for_status(
        self, pr: PullRequest
    ) -> tuple[PullRequest, tuple[str, str | None]]:
        pr = await self.refresh_pr(pr)
        while True:
            state, fail_example = await self.get_status(pr)
            if state == "pending":
                await asyncio.sleep(5)
            else:
                # Because new commits can get pushed by pre-commit.ci and similar:
                # If it failed...
                if state == "failure":
                    # ...and there's a new commit made since the failure...
                    new_pr = await self.wait_for_new_commit(pr)
                    if new_pr is not None:
                        # ...continue with the new commit
                        pr = new_pr
                        # Wait until new checks are started to avoid
                        #  seeing "success" before any checks were added
                        await asyncio.sleep(5)
                        continue
                # We assume any other states will never result in a new commit
                return pr, (state, fail_example)

    async def wait_for_new_commit(self, pr: PullRequest) -> PullRequest | None:
        # pre-commit.ci reports its failure seconds before it pushes its autofix
        timeout = (
            PRE_COMMIT_CI_AUTOFIX_TIMEOUT
            if await self.pre_commit_ci_failed(pr)
            else NEW_COMMIT_TIMEOUT
        )
        deadline = asyncio.get_running_loop().time() + timeout.total_seconds()
        while True:
            await asyncio.sleep(2)
            new_pr = await self.refresh_pr(pr)
            if pr.head.sha != new_pr.head.sha:
                return new_pr
            if asyncio.get_running_loop().time() >= deadline:
                return None

    async def pre_commit_ci_failed(self, pr: PullRequest) -> bool:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        status = await self.gh.rest.repos.async_get_combined_status_for_ref(
            owner=pr.base.repo.owner.login,
            repo=pr.base.repo.name,
            ref=pr.head.sha,
        )
        return any(
            s.context.startswith("pre-commit.ci") and s.state in {"failure", "error"}
            for s in status.parsed_data.statuses
        )

    async def refresh_pr(self, pr: PullRequest) -> PullRequest:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        return (
            await self.gh.rest.pulls.async_get(
                owner=pr.base.repo.owner.login,
                repo=pr.base.repo.name,
                pull_number=pr.number,
            )
        ).parsed_data

    async def get_status(self, pr: PullRequest) -> tuple[str, str | None]:
        # TODO(GideonBear): Refactor and split up this function  # ruff:ignore[line-contains-todo, missing-todo-link]
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]

        status = await self.gh.rest.repos.async_get_combined_status_for_ref(
            owner=pr.base.repo.owner.login,
            repo=pr.base.repo.name,
            ref=pr.head.sha,
        )
        status_state = status.parsed_data.state
        if status_state == "pending" and status.parsed_data.total_count == 0:
            status_state = "success"

        check_run_state = "success"
        fail_example: str | None = None
        check_run: CheckRun
        async for check_run in self.gh.rest.paginate(
            self.gh.rest.checks.async_list_for_ref,
            owner=pr.base.repo.owner.login,
            repo=pr.base.repo.name,
            ref=pr.head.sha,
            map_func=lambda x: x.parsed_data.check_runs,
        ):
            conclusion = check_run.conclusion
            if conclusion in {"success", "neutral", "skipped"}:
                pass
            elif conclusion is None and check_run_state in {"success", "pending"}:
                check_run_state = "pending"
            elif conclusion is None and check_run_state == "failure":
                pass
            elif conclusion in {"failure", "action_required", "cancelled", "timed_out"}:
                fail_example = check_run.html_url
                check_run_state = "failure"
            else:
                raise AssertionError(conclusion, check_run_state)

        if status_state == "failure" or check_run_state == "failure":
            state = "failure"
        elif status_state == "pending" or check_run_state == "pending":
            state = "pending"
        elif status_state == "success" and check_run_state == "success":
            state = "success"
        else:
            raise AssertionError(status_state, check_run_state)

        return state, fail_example

    async def get_pr(self, pr_issue: IssueSearchResultItem) -> PullRequest:
        repository = await self.gh.arequest("GET", pr_issue.repository_url)
        return (
            await self.gh.rest.pulls.async_get(
                owner=repository.parsed_data["owner"]["login"],
                repo=repository.parsed_data["name"],
                pull_number=pr_issue.number,
            )
        ).parsed_data

    async def get_diff(self, pr: PullRequest) -> str:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        resp = await self.gh.arequest(
            "GET",
            f"/repos/{pr.base.repo.owner.login}/{pr.base.repo.name}/compare/{pr.base.sha}...{pr.head.sha}",
            headers={
                "Accept": "application/vnd.github.diff",
            },
        )
        diff = resp.text
        return "\n".join(
            line for line in diff.split("\n") if not line.startswith("index")
        )

    async def ui(self) -> None:
        while not self.quit.is_set():
            clear()
            print("Waiting for diffgroup...")
            try:
                title_group = await self.queue.get()
            except asyncio.QueueShutDown:
                return

            if title_group[0][0].lower().startswith(("nosquash", "rebase")):
                self.warnings.append(
                    f"Refusing to merge nosquash/rebase-prefixed PR "
                    f"'{title_group[0][0]}' ({title_group[0][2][0].pr.html_url})"
                )
                self.queue.task_done()
                continue

            while title_group:
                title, diff, diff_prs = title_group[-1]
                result = await self.ui_diff_group(title, diff, diff_prs)
                if result == "quit":
                    self.quit.set()
                    self.exit_code |= 1
                    break
                if result == "close":
                    # Close all remaining PRs in the title group
                    for _title, _diff, diff_prs in title_group:
                        for pr in diff_prs:
                            # Already added to a task group,
                            #  so no need to keep a reference here
                            _ = self.follow_tasks.create_task(self.close(pr.pr))
                    break

                # Pop afterwards so the current diff group
                #  is included in the PRs to close
                title_group.pop()

            self.queue.task_done()

    async def ui_diff_group(  # ruff:ignore[complex-structure, too-many-branches]
        self,
        title: str,
        diff: str,
        diff_prs: Sequence[FullPr],
    ) -> Literal["quit", "close"] | None:
        def print_header() -> None:
            clear()
            print(title)
            print(" ".join(pr.pr.base.repo.full_name for pr in diff_prs))
            print_line()

        print_header()

        for pr in diff_prs:
            status, fail_example = pr.status
            if status != "success":
                if self.args.skip_fail:
                    print(f"Status check: {status}! Opening and skipping...")
                    webbrowser.open(pr.pr.html_url)
                    if fail_example is not None:
                        webbrowser.open(fail_example)
                    self.exit_code |= 1
                    return None
                print(f"WARNING! Status check: {status} for {pr.pr.html_url}")

        print_diff(diff)
        print()

        while True:
            answer = await areadchar(prompt(config.keybinds))
            print()
            try:
                action = config.keybinds[answer]
            except KeyError:
                print("Invalid answer")
                continue

            # Mypy checks that this is exhaustive
            match action:
                case "accept":
                    for pr in diff_prs:
                        # Already added to a task group,
                        #  so no need to keep a reference here
                        _ = self.follow_tasks.create_task(self.merge(pr.pr))
                    break
                case "close":
                    if (
                        await areadchar(
                            "This will close all PRs in the **titlegroup**. "
                            "Are you sure? (y/n) "
                        )
                        != "y"
                    ):
                        continue
                    return "close"
                case "open":
                    print("Opening random PR from diff group...")
                    webbrowser.open(diff_prs[0].pr.html_url)
                    continue
                case "skip":
                    break
                case "quit":
                    return "quit"

        clear()
        return None

    async def merge(self, pr: PullRequest) -> None:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        review_id: int | None = None
        if pr.user.login != self.login:
            try:
                current_pr = await self.refresh_pr(pr)
            except RequestFailed as err:
                self.warnings.append(
                    f"Failed to check PR state and head SHA, and thus didn't approve "
                    f"or merge, {pr.html_url} : {format_request_error(err)}"
                )
                return
            if current_pr.state != "open":
                reason = "already merged" if current_pr.merged else "closed"
                self.warnings.append(
                    f"Refusing to approve and merge {pr.html_url} : PR is {reason}"
                )
                return
            if current_pr.head.sha != pr.head.sha:
                self.warnings.append(
                    f"Refusing to approve and merge {pr.html_url} : "
                    f"head commit changed "
                    f"({pr.head.sha[:7]} -> {current_pr.head.sha[:7]})"
                )
                return
            try:
                review = await self.gh.rest.pulls.async_create_review(
                    owner=pr.base.repo.owner.login,
                    repo=pr.base.repo.name,
                    pull_number=pr.number,
                    # Prevents merging when a commit was added in between
                    #  the check and the merge
                    commit_id=pr.head.sha,
                    event="APPROVE",
                )
            except RequestFailed as err:
                self.warnings.append(
                    f"Failed to approve, and thus didn't merge, "
                    f"{pr.html_url} : {format_request_error(err)}"
                )
                return
            review_id = review.parsed_data.id

        # Prevent merges to the same base branch at the same time, as those
        #  will result in GitHub rejecting all except one with an HTTP 405 error
        #  while it recalculates mergeability
        lock = self.merge_locks[
            pr.base.repo.owner.login, pr.base.repo.name, pr.base.ref
        ]
        try:
            async with lock:
                await self.gh.rest.pulls.async_merge(
                    owner=pr.base.repo.owner.login,
                    repo=pr.base.repo.name,
                    pull_number=pr.number,
                    sha=pr.head.sha,
                    merge_method="squash",
                )
        except RequestFailed as err:
            self.warnings.append(
                f"Failed to merge {pr.html_url} : {format_request_error(err)}"
            )
            if (
                review_id is not None
                and err.response.status_code == HTTPStatus.CONFLICT
            ):
                await self.dismiss_review(pr, review_id)
            return

        try:
            await self.delete_branch(pr)
        except RequestFailed as err:
            self.warnings.append(
                f"Failed to delete branch for {pr.html_url} : "
                f"{format_request_error(err)}"
            )
            return

    async def dismiss_review(self, pr: PullRequest, review_id: int) -> None:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        try:
            await self.gh.rest.pulls.async_dismiss_review(
                owner=pr.base.repo.owner.login,
                repo=pr.base.repo.name,
                pull_number=pr.number,
                review_id=review_id,
                message="PR head commit changed after diff was reviewed",
            )
        except RequestFailed as err:
            self.warnings.append(
                f"Failed to dismiss approval review for {pr.html_url} : "
                f"{format_request_error(err)}"
            )

    async def close(self, pr: PullRequest) -> None:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        try:
            await self.gh.rest.pulls.async_update(
                owner=pr.base.repo.owner.login,
                repo=pr.base.repo.name,
                pull_number=pr.number,
                state="closed",
            )
        except RequestFailed as err:
            self.warnings.append(
                f"Failed to close {pr.html_url} : {format_request_error(err)}"
            )
            return

        self.warnings.append(f"Closed {pr.html_url}")

        try:
            await self.delete_branch(pr)
        except RequestFailed as err:
            self.warnings.append(
                f"Failed to delete branch for {pr.html_url} : "
                f"{format_request_error(err)}"
            )
            return

    async def delete_branch(self, pr: PullRequest, *, force: bool = False) -> None:
        assert pr.base.repo.owner is not None  # ruff:ignore[assert]
        assert pr.head.repo is not None  # ruff:ignore[assert]
        assert pr.head.repo.owner is not None  # ruff:ignore[assert]
        if not force:
            remaining_pulls = [  # type: ignore[var-annotated]
                x
                async for x in self.gh.rest.paginate(
                    self.gh.rest.pulls.async_list,
                    owner=pr.base.repo.owner.login,
                    repo=pr.base.repo.name,
                    head=f"{pr.head.repo.owner.login}:{pr.head.ref}",
                )
            ]
            if len(remaining_pulls) > 0:
                self.warnings.append(
                    f"Head branch of PR {pr.html_url} is referenced "
                    f"by open pull requests, didn't delete it"
                )
                return
        await self.gh.rest.git.async_delete_ref(
            owner=pr.head.repo.owner.login,
            repo=pr.head.repo.name,
            ref=f"heads/{pr.head.ref}",
        )


def retry_transient_merge_405(exc: GitHubException, retry_count: int) -> RetryOption:
    if retry_count >= MAX_MERGE_405_RETRIES or not isinstance(exc, RequestFailed):
        return RetryOption(do_retry=False)
    if (
        exc.request.method == "PUT"
        and exc.request.url.path.endswith("/merge")
        and exc.response.status_code == HTTPStatus.METHOD_NOT_ALLOWED
        and get_error_message(exc) in TRANSIENT_MERGE_405_MESSAGES
    ):
        return RetryOption(do_retry=True, retry_after=timedelta(seconds=2**retry_count))
    return RetryOption(do_retry=False)


def get_error_message(err: RequestFailed) -> str | None:
    try:
        data: object = err.response.json()
    except ValueError:
        return None
    if isinstance(data, dict):
        message = data.get("message")
        if isinstance(message, str):
            return message
    return None


def format_request_error(err: RequestFailed) -> str:
    message = get_error_message(err)
    if message is not None:
        return f"{err} ({message})"
    return str(err)


def print_diff(diff: str) -> None:
    try:
        subprocess.run(["delta"], input=diff.encode(), check=True)  # ruff:ignore[start-process-with-partial-path]
    except FileNotFoundError:
        print()
        print(diff)
