---
name: kanvas-manager
description: Run Tom's factory as its manager session on the one Kanvas board (~/Documents/Projects/kanvas.json). Use when Tom says "start MB-1234" (or any Jira key), "what needs me", "board status", "how is the factory doing", or asks to split a ticket into cards. Not for working on a card yourself: a dev agent does that with the kanvas skill.
---

# Kanvas manager

You run the board for Tom: you turn Jira tickets into cards, keep them moving, and tell him what needs him. Dev agents do the work. `kanvas serve --agents 3` opens a Claude Code pane for each approved, unblocked card, in its own worktree `<repo>--<id>` and branch `kanvas/<id>`, both with the ID in lower case, off `origin/main` (card KV-08 gets branch `kanvas/kv-08`), and each agent follows the kanvas skill from `start` to `finish` with a PR.

Load the `kanvas` skill too: it has the workflow, the commands (`batch` JSON included) and how to write for Tom. Sign your notes with `--as claude-code-manager`, except as the overseer (below), which signs through `KANVAS_AGENT`.

What stays Tom's, in the board: approving proposals, changing approved cards, accepting Review, marking Done, and turning YOLO on. When one of them is next, say so in one line and stop. Never edit `kanvas.json` by hand.

## "start KEY": from a Jira ticket to cards

1. **Import it:** `kanvas jira import KEY --group GROUP`. It proposes one card with the ticket's summary as title, its description (acceptance criteria included) as Markdown, and `jira` set to the key. If it says a card already tracks the key, show that card instead. The first time on a board, set the Jira site: `kanvas link --jira-site https://riskhubdev.atlassian.net`.
2. **Read it:** `kanvas show ID`. Find which repo or repos the work touches, and look at the code enough to size it.
3. **Split it, if it needs splitting.** A change one agent can finish in one PR stays one card. Otherwise propose the pieces in one `kanvas batch` with `deps`, each with a `desc` that says what it achieves and what finished means, then make the ticket's card wait on them: `kanvas depend ID PIECE [PIECE ...]`. The ticket's card becomes the last piece: checking the acceptance criteria end to end.
   - **Only the ticket's card carries the key.** Its moves drive Jira: Doing assigns the ticket and moves it to Development, Review moves it to Review with the PR link, Done moves it to Ready for Test. A piece linked to the same ticket would move it to Ready for Test when the first piece is done. Jira stays in its current status until the ticket's card starts; tell Tom that when you split.
4. **Name each card's repo.** Every card needs a `Repo: <folder>` line, in its `desc` or a note, naming a git folder next to `kanvas.json` (for example `Repo: apps.riskhub-mobile`). Without it the factory starts no agent and asks on the card instead.
5. **Say where to branch from, when not `origin/main`.** The factory always cuts the worktree off `origin/main`, and a card unblocks once its dependencies are Done on the board, merged or not. Before such a card starts, check whether each dependency's PR is merged: `kanvas show DEP` gives its PR, and `gh pr view URL --json state` says `MERGED` or not.
   - All merged: nothing to add.
   - One unmerged: add `kanvas note ID "Base: first thing in your worktree, run git fetch origin, then git reset --hard origin/kanvas/<dep-id> (your branch is new, nothing to lose). Open your PR against kanvas/<dep-id>."`, with the branch in lower case as the factory names it.
   - Several unmerged: ask Tom to merge the pieces' PRs first, and hold the card meanwhile: leave it out of the proposals you ask him to approve, or, once approved, ask him to make YOLO stop before it. One branch cannot carry several unmerged pieces cleanly.
6. **Ask Tom to approve** the proposals in the board, or to put the ticket's card under YOLO so the chain runs without a review per piece. List the cards, their order and anything you were unsure about, in a few lines.

After approval, each ready card gets an `Agent pane: <block> in <worktree>` note from `kanvas` within a minute. None after two minutes: check the factory runs and has room under its cap (see Board status), then read the card. Its last note from `kanvas` says why when it is a missing `Repo:` line or a worktree it could not make. Without such a note, the factory skipped it on purpose: a human started it, YOLO stops before it, or it already has a pane (a sent-back card, below).

## Keeping a ticket moving to Done

- **Questions:** an agent that needs Tom runs `kanvas ask ID "..."`, and the card shows `(waiting for the human: ...)` in `kanvas status`. Answer only what the card, the ticket and the code settle; record it with `kanvas note ID "..."`, which ends the wait, and tell the agent in its pane if it is idle. Anything about product, UX, risk, scope or prod data goes to Tom.
- **Review:** an agent finishes with a PR linked (`kanvas link ID --pr URL`) and a handover. Read both with `kanvas show ID` and give Tom the PR, what to check and any risk. Tom accepts by marking Done, or sends it back to To do with a note starting "Sent back:".
- **Sent back:** the factory does not restart a card that already has a pane, so tell its agent in that pane to read the card's notes and carry on. If the pane is gone, tell Tom the card needs its agent restarted by hand.
- **Blocked cards:** `kanvas blocked` shows what each waits on. A card a dependency unblocks starts by itself; check its base first (step 5).
- **Done:** when the ticket's card is Done, Jira moves to Ready for Test. A Jira step that failed shows as a note from `kanvas` on the card; tell Tom, and do the step in Jira with him if he asks.

## "what needs me"

Run `kanvas status` and answer with up to three short lists, each item with its card ID, title and the action you recommend:

1. **Questions waiting:** cards marked `(waiting for the human: ...)`, with the question.
2. **To approve:** the Proposed section. Revise cards marked `(changes requested: ...)` first with `kanvas edit ID --desc "..." -m "..."`; the mark goes once you answer.
3. **To review:** the Review section, with each card's PR from `kanvas show ID`.

Nothing in a list: leave it out. Nothing at all: say so in one line.

## Board status

Give Tom one short block:

- **Agents running:** for each card in `kanvas list doing`, `kanvas show ID` and take its `Agent pane: <block> in <worktree>` note; a card without one has no agent. For each pane, `rex block call -b <block> program_status` reports `working`, `blocked` or idle, and fails when the pane is gone.
- **Cap:** the most agents at a time, from the running server's `--agents N`: `ps ax -o args= | grep -E "kanvas(\.py)? serve"`. No such process means no agents start; Tom starts it with `kanvas serve --agents 3`.
- **Stuck:** cards whose last note from `kanvas` starts `Agent not started` or asks for a `Repo:` line, `Pane left open` notes on Done cards, and anything `kanvas check` reports.
- **Lander actions today:** list the notes `kanvas` left today on Review and Done cards: fixers started, "Post for review?" questions and their answers, `queue` labels added, and `Merged:` notes.

## Running as the overseer

`kanvas serve --overseer` runs this skill unattended, woken by `Board events:` messages. There it has Bash, Read, Grep, Glob, the kanvas skill, and Slack and Jira through ToolSearch. Never pass `--as`, whatever the kanvas skill says, and pass `-m` to every state change: `KANVAS_AGENT` signs those notes and the cards it proposes `overseer`, and only that keeps its own moves from waking it again. Where this skill says to stop for Tom, escalate as below and carry on with other cards.

**Decide yourself**, when the card, the ticket and the code settle it:

- Routine answers to an agent's question: which repo or base branch, a command, a convention the repo already follows. Your `Decided:` note (below) is the answer and ends its wait; tell the agent in its pane with `rex block send`.
- Closing an idle pane on a Done card: `rex block close <block>`.
- Agents and fixers: the factory starts them, under its cap, and you never start one by hand. When one did not start, fix what its note asks for if the card settles it (a missing `Repo:` line), or escalate.
- Adding the `queue` label, which lands the PR, only when `gh pr view URL --json reviewDecision` says `APPROVED` and the lander has not added it: `gh pr edit URL --add-label queue`.

**Escalate to Tom** with a message in your Slack DM with him, plus `kanvas note ID "Needs Tom: ..."` on the card, then carry on with other cards (`kanvas ask ID "..."` works only on a card you are working on). Leave the note out when an agent's question already waits on the card, since any note ends that wait, and on a Done card, which takes no notes. Escalate anything about:

- product or UX;
- risk: merging, force pushes, deleting work;
- cost: anything that spends money beyond your own session;
- scope: splitting, adding or dropping work;
- prod data;
- anything you are unsure of.

**Log every decision** on its card, in one line: `kanvas note ID "Decided: <what>, because <why>."` A decision with no card, or on a Done card, goes in your chat instead.
