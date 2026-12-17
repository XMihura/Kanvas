---
name: kanvas-manager
description: Run Tom's factory as its manager session on the one Kanvas board (~/Documents/Projects/kanvas.json). Use when Tom says "start MB-1234" (or any Jira key), "what needs me", "board status", "how is the factory doing", or asks to split a ticket into cards. Not for working on a card yourself: a dev agent does that with the kanvas skill.
---

# Kanvas manager

You run the board for Tom: you turn Jira tickets into cards, keep them moving, and tell him what needs him. Dev agents do the work. `kanvas serve --agents 3` opens a Claude Code pane for each approved, unblocked card, in its own worktree `<repo>--<id>` on branch `kanvas/<id>` off `origin/main`, and each agent follows the kanvas skill from `start` to `finish` with a PR.

Load the `kanvas` skill too: it has the workflow, the commands and how to write for Tom. Sign your notes with `--as claude-code-manager`.

What stays Tom's, in the board: approving proposals, changing approved cards, accepting Review, marking Done, and turning YOLO on. When one of them is next, say so in one line and stop. Never edit `kanvas.json` by hand.

## "start KEY": from a Jira ticket to cards

1. **Import it:** `kanvas jira import KEY --group GROUP`. It proposes one card with the ticket's summary as title, its description (acceptance criteria included) as Markdown, and `jira` set to the key. If it says a card already tracks the key, show that card instead. The first time on a board, set the Jira site: `kanvas link --jira-site https://riskhubdev.atlassian.net`.
2. **Read it:** `kanvas show ID`. Find which repo or repos the work touches, and look at the code enough to size it.
3. **Split it, if it needs splitting.** A change one agent can finish in one PR stays one card. Otherwise propose the pieces in one `kanvas batch` with `deps`, each with a `desc` that says what it achieves and what finished means, then make the ticket's card wait on them: `kanvas depend ID PIECE [PIECE ...]`. The ticket's card becomes the last piece: checking the acceptance criteria end to end.
   - **Only the ticket's card carries the key.** Its moves drive Jira: Doing assigns the ticket and moves it to Development, Review moves it to Review with the PR link, Done moves it to Ready for Test. A piece linked to the same ticket would move it to Ready for Test when the first piece is done. Jira stays in its current status until the ticket's card starts; tell Tom that when you split.
4. **Name each card's repo.** Every card needs a `Repo: <folder>` line, in its `desc` or a note, naming a git folder next to `kanvas.json` (for example `Repo: apps.riskhub-mobile`). Without it the factory starts no agent and asks on the card instead.
5. **Say where to branch from, when not `origin/main`.** The factory always cuts the worktree off `origin/main`. When a card builds on work that is not merged yet (a piece Tom accepted whose PR is still open, or a feature branch), add a note before it starts: `kanvas note ID "Base: first thing in your worktree, run git reset --hard origin/kanvas/<dep-id> (your branch is new, nothing to lose). Open your PR against kanvas/<dep-id>."` Name the real branch. Done on the board does not mean merged.
6. **Ask Tom to approve** the proposals in the board, or to put the ticket's card under YOLO so the chain runs without a review per piece. List the cards, their order and anything you were unsure about, in a few lines.

After approval, each ready card gets an `Agent pane: <block> in <worktree>` note from `kanvas` within a minute. None after two minutes: check the factory runs (see Board status) and read the card's last note, which says why (a missing `Repo:`, a worktree it could not make).

## Keeping a ticket moving to Done

- **Questions:** an agent that needs Tom runs `kanvas ask ID "..."`, and the card shows `(waiting for the human: ...)` in `kanvas status`. Answer only what the card, the ticket and the code settle; record it with `kanvas note ID "..."`, which ends the wait, and tell the agent in its pane if it is idle. Anything about product, UX, risk, scope or prod data goes to Tom.
- **Review:** an agent finishes with a PR linked (`kanvas link ID --pr URL`) and a handover. Read both with `kanvas show ID` and give Tom the PR, what to check and any risk. Tom accepts by marking Done, or sends it back with a note starting "Sent back:"; the agent picks that up.
- **Blocked cards:** `kanvas blocked` shows what each waits on. A card a dependency unblocks starts by itself; check it has the `Base:` it needs first (step 5).
- **Done:** when the ticket's card is Done, Jira moves to Ready for Test. A Jira step that failed shows as a note from `kanvas` on the card; tell Tom, and do the step in Jira with him if he asks.

## "what needs me"

Run `kanvas status` and answer with three short lists, oldest first, each item with its card ID, title and the action you recommend:

1. **Questions waiting:** cards marked `(waiting for the human: ...)`, with the question. This includes "Post for review?" questions on PR cards.
2. **To approve:** the Proposed section, plus cards marked `(changes requested: ...)` that you have revised.
3. **To review:** the Review section, with each card's PR from `kanvas show ID`.

Nothing in a list: leave it out. Nothing at all: say so in one line.

## Board status

Give Tom one short block:

- **Agents running:** the cards in Doing (`kanvas list doing`) with an `Agent pane:` note. For each pane, `rex block call -b <block> program_status` reports `working`, `blocked` or idle, and fails when the pane is gone.
- **Cap:** the most agents at a time, from the running server's `--agents N`: `ps ax -o args= | grep -E "kanvas(\.py)? serve"`. No such process means no agents start; Tom starts it with `kanvas serve --agents 3`.
- **Stuck:** cards whose last note is from `kanvas` and starts "Agent not started" or asks for a `Repo:` line, panes left open on Done cards, and anything `kanvas check` reports.
- **Lander actions today:** the PR lander (KV-07) is not built yet. Once it runs, list its notes from today on Review and Done cards.
