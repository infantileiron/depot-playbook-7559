import time
from threading import Barrier, Thread

from app.domain.contracts import POLICY
from tests.support import CatalogCase, VIEWER

SECTIONS = 160
CLIENTS = 8
QUERIES_PER_CLIENT = 25
P95_BUDGET_SECONDS = 0.1

TOPICS = {
    "pickup": ["取件", "最迟", "预约", "保留"],
    "return": ["归还", "交还", "延误", "逾期"],
    "inspection": ["验收", "清点", "暂存", "核对"],
}


def manual_events():
    events = []
    names = sorted(TOPICS)
    for index in range(SECTIONS):
        topic = names[index % len(names)]
        record = {
            "topic": topic, "title": f"规程第{index}段",
            "terms": TOPICS[topic][:2] + [f"term{index % 40}"],
            "source": f"GL-{topic.upper()}", "version": 1 + index % 3,
            "section": f"{index // 16}.{index % 16}", "access": "public",
            "passage": f"第{index}段：请在预约后 {5 + index % 30} 分钟内办结，超时转候补。",
        }
        events.append({"id": f"sec-{index:03d}", "sequence": 1, "record": record})
    for index in range(40):  # identical copies synced by a second branch
        original = events[index]["record"]
        events.append({"id": f"B-{index:03d}", "sequence": 1, "record": dict(original)})
    for index in range(40, 48):  # same edition and section, conflicting retention
        original = events[index]["record"]
        events.append({"id": f"B-{index:03d}", "sequence": 1, "record": dict(
            original, passage=f"第{index}段：请在预约后 {30 + index} 分钟内办结，超时转候补。")})
    return events


class ConcurrencyPerformanceTests(CatalogCase):
    def test_p95_latency_under_100ms_with_160_sections_and_8_clients(self):
        self.edit("stage", {"policy": POLICY}, "policy")
        self.edit("ingest", {"events": manual_events()}, "bulk-sync")
        release = self.edit("publish", {"revision": 1, "expected_generation": 0}, "release")
        queries = [{"text": "最迟 取件"}, {"text": "归还 延误"}, {"text": "验收 清点"},
                   {"text": "保留 预约"}, {"text": "term7"}]
        for query in queries:  # warm the page cache before measuring
            self.catalog.search(VIEWER, query)
        gate = Barrier(CLIENTS)
        latencies = []
        failures = []

        def client(rounds):
            gate.wait(timeout=5)
            for step in range(rounds):
                started = time.perf_counter()
                try:
                    result = self.catalog.search(VIEWER, queries[step % len(queries)])
                    if result["generation"] != release["generation"]:
                        failures.append("stale generation")
                except Exception as error:  # noqa: BLE001 - collected and asserted below
                    failures.append(error)
                latencies.append(time.perf_counter() - started)

        threads = [Thread(target=client, args=(QUERIES_PER_CLIENT,)) for _ in range(CLIENTS)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(failures, [])
        self.assertEqual(len(latencies), CLIENTS * QUERIES_PER_CLIENT)
        ordered = sorted(latencies)
        p95 = ordered[round(0.95 * len(ordered)) - 1]
        self.assertLess(p95, P95_BUDGET_SECONDS,
                        f"p95 {p95 * 1000:.1f} ms exceeds 100 ms budget")
