"""Opt-in service benchmark: ./tools/test-backend zerver.tests.benchmark_message_forward"""

import tracemalloc
from statistics import median
from time import perf_counter

from django.db import transaction

from zerver.actions.message_forward import forward_messages
from zerver.lib.addressee import Addressee
from zerver.lib.test_classes import ZulipTestCase
from zerver.lib.test_helpers import queries_captured
from zerver.models import Message, UserMessage
from zerver.models.clients import get_client


class ForwardBenchmark(ZulipTestCase):
    def test_measure(self) -> None:
        sender = self.example_user("hamlet")
        other = self.example_user("cordelia")
        client = get_client("website")
        ids = [
            self.send_personal_message(self.example_user("othello"), sender, str(i))
            for i in range(100)
        ]
        targets = [("dm", Addressee.for_user_profile(other))]
        for n, names in [
            (2, ["cordelia"]),
            (6, ["cordelia", "iago", "othello", "aaron", "prospero"]),
        ]:
            channel = self.subscribe(sender, f"Benchmark {n}")
            for name in names:
                self.subscribe(self.example_user(name), channel.name)
            targets.append((f"channel{n}", Addressee.for_stream_id(channel.id, "benchmark")))

        def measure(target: Addressee, size: int, batch: bool, mode: str) -> float:
            selection = ids[:size]

            def send() -> list[int]:
                chunks = [selection] if batch else [[mid] for mid in selection]
                return [
                    new
                    for chunk in chunks
                    for _, new in forward_messages(sender, client, chunk, target)
                ]

            with transaction.atomic():
                if mode == "sql":
                    with queries_captured(keep_cache_warm=True) as queries:
                        new = send()
                    value = float(len(queries))
                elif mode == "memory":
                    tracemalloc.start()
                    try:
                        new = send()
                        value = float(tracemalloc.get_traced_memory()[1])
                    finally:
                        tracemalloc.stop()
                else:
                    start = perf_counter()
                    new = send()
                    value = (perf_counter() - start) * 1000
                self.assertEqual(Message.objects.filter(id__in=new).count(), size)
                rows = UserMessage.objects.filter(message_id__in=new).count()
                transaction.set_rollback(True)
            return float(rows) if mode == "rows" else value

        for label, target in targets:
            forward_messages(sender, client, ids[:1], target)
            for size in (1, 10, 50, 100):
                for batch in (False, True):
                    rows = measure(target, size, batch, "rows")
                    samples = [measure(target, size, batch, "time") for _ in range(3)]
                    sql = measure(target, size, batch, "sql")
                    peak = measure(target, size, batch, "memory")
                    print(
                        "BENCH",
                        label,
                        size,
                        "B" if batch else "A",
                        int(sql),
                        int(rows),
                        int(peak),
                        round(median(samples), 2),
                        flush=True,
                    )
