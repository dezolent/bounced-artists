"""Opt-in timing breakdown using real writes and offline, zero-latency responses."""
from time import perf_counter
from unittest.mock import patch

from django.db import connection
from django.test import TestCase

from provenance.collectors.runner import run_due
from provenance.models import SyncRun
from provenance.tests import test_batches


class CollectionBenchmark(TestCase):
    setUp = test_batches.BatchTests.setUp
    social = test_batches.BatchTests.social

    def test_persistence(self):
        sql = []
        def timed(execute, statement, params, many, context):
            start = perf_counter()
            result = execute(statement,params,many,context)
            sql.append(perf_counter()-start)
            return result

        def adapter(platform,budget):
            def fetch(path, **params):
                budget.take()
                if path == "/channels/details":
                    return {"channel":{"id":"benchmark"}}
                if path == "/channels/videos":
                    start = 12 if params.get("cursor") else 0
                    return {"videos":[{"id":f"item{n}"} for n in range(start,start+12)],
                            "next_cursor":None if start else "second"}
                if path == "/videos/details":
                    return {"video":{"id":params["video"],"view_count":42,"like_count":5}}
                return {"shorts":[],"videos":[],"playlists":[]}
            return fetch

        start = perf_counter()
        with connection.execute_wrapper(timed), patch("provenance.collectors.providers.omkar_client",side_effect=adapter):
            result = run_due()
        wall = perf_counter()-start
        self.assertEqual(result["succeeded"],1)
        counts = SyncRun.objects.get().counts_json
        print("collection wall ms",round(wall*1000,2),"sql calls",len(sql),"sql ms",round(sum(sql)*1000,2),
              "rows",counts["rows_seen"],"attempts",counts["requests"],"job ms",int(counts["elapsed_seconds"]*1000),
              "persist ms",int(counts["persist_seconds"]*1000))
