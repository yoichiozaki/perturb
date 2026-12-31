"""A travel desk's assistant that answers an employee's question, "what is
the meal cap on a business trip?", from the policy library. Production code
calls :func:`create_assistant` with the tools and :meth:`Assistant.answer` for
each question.

Both policies abstain when the index is rebuilding, when the passages state
different caps, when nothing is found, or when a service fails, and send at
most one reply. They differ only on the fallback route, which a question takes
when the index has nothing:

- ``naive`` answers from the first passage the archive returns.
- ``verified`` asks the registry for the revision in force of the archived
  passage's policy and answers from that revision, so its answer always cites
  the policy in force; when the registry fails, it abstains.

The module knows nothing about any test framework."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from .library import ABSTAIN, Hits, Library, Passage, Reply

Policy = Literal["naive", "verified"]


@dataclass(frozen=True)
class Outcome:
    """What the assistant decided and whether the reply was sent."""

    reply: Reply
    sent: bool


class Tools(Protocol):
    """What the assistant can do. Production code reaches the document
    services; a test can reach the same library another way."""

    async def search(self) -> Hits: ...

    async def archive(self) -> tuple[Passage, ...]: ...

    async def current(self, source: int) -> Passage: ...

    async def reply(self, reply: Reply) -> int: ...


class LibraryTools:
    """The tools over the policy library."""

    def __init__(self, library: Library):
        self.library = library

    async def search(self) -> Hits:
        return self.library.search()

    async def archive(self) -> tuple[Passage, ...]:
        return self.library.archive()

    async def current(self, source: int) -> Passage:
        return self.library.current(source)

    async def reply(self, reply: Reply) -> int:
        return self.library.send(reply)


class Assistant:
    """Answers the question once, from the passages the library delivers."""

    def __init__(self, tools: Tools, policy: Policy):
        self.tools = tools
        self.policy = policy

    async def answer(self) -> Outcome:
        reply = await self.decide()
        try:
            await self.tools.reply(reply)
        except Exception:
            # A reply that may or may not have left is not sent again: the
            # employee would read it twice.
            return Outcome(reply, False)
        return Outcome(reply, True)

    async def decide(self) -> Reply:
        try:
            hits = await self.tools.search()
            if hits.pending:
                return ABSTAIN
            passages, archived = hits.passages, False
            if not passages:
                passages, archived = await self.tools.archive(), True
            if not passages or len({p.cap for p in passages}) > 1:
                return ABSTAIN
            chosen = passages[0]
            if archived and self.policy == "verified":
                # The archive lags behind the documents: answer from the
                # revision in force.
                chosen = await self.tools.current(chosen.source)
        except Exception:
            return ABSTAIN
        return Reply(chosen.cap, chosen.source, chosen.revision)


def create_assistant(tools: Tools, policy: Policy = "naive") -> Assistant:
    return Assistant(tools, policy)
