"""Bounded real Git blob/decoded image fixtures; no GitHub/provider requests."""

import base64
import copy
import hashlib
import io
import json
import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch as mock_patch
from urllib.parse import urlsplit

from PIL import Image

from xautoposter.central_config import DEFAULT_CONFIG
from xautoposter.central_control import Store as Control
from xautoposter.content_media import LocalMediaStore
from xautoposter.database import Database
from xautoposter.github_postbox import (
    API,
    BRANCH,
    GitHubClient,
    PostboxError,
    Store,
    approval_reason,
    cleanup_published,
    delivery_assets,
    encoded,
    reconcile_cleanup,
    sync,
)
from xautoposter.util import iso

NOW = datetime(2026, 10, 28, 8, tzinfo=UTC)
OWNER = "owner@example.com"
TARGET = {"account_id": "1646170595720302592", "channel_id": "channel"}


def blob_sha(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()


def image_bytes(color="red"):
    stream = io.BytesIO()
    Image.new("RGB", (12, 8), color).save(stream, format="PNG")
    return stream.getvalue()


def sent_post(post, remote_id, now):
    return {
        "id": remote_id,
        "status": "sent",
        "channelId": TARGET["channel_id"],
        "text": post["text"],
        "sentAt": iso(now),
        "externalLink": "https://x.com/" + TARGET["account_id"] + "/status/1234567890123456789",
        "metadata": {"__typename": "TwitterPostMetadata", "retweet": None},
    }


class GitFixture:
    def __init__(self, now=NOW):
        self.files, self.blobs, self.trees, self.commits, self.calls = {}, {}, {}, {}, []
        self.head = self.tree = None
        self.patch_timeout = self.patch_conflict = False
        self.concurrent_head = None
        self.now = now

    def commit(self):
        self.tree = hashlib.sha1(encoded(self.files).encode()).hexdigest()
        parent = self.head
        self.head = hashlib.sha1((self.tree + str(len(self.commits))).encode()).hexdigest()
        self.trees[self.tree] = copy.deepcopy(self.files)
        self.commits[self.head] = {
            "tree": {"sha": self.tree},
            "sha": self.head,
            "parents": [{"sha": parent}] if parent else [],
        }

    def put(self, path, raw, *, mode="100644", kind="blob"):
        oid = blob_sha(raw)
        self.blobs[oid] = raw
        self.files[path] = {"sha": oid, "size": len(raw), "mode": mode, "type": kind}

    def post(self, *, post_id=None, version=1, ready=True, text="用户原样成稿。 #测试\n", images=0):
        post_id = post_id or str(uuid.uuid4())
        prefix = "inbox/" + post_id + "/"
        manifest = {
            "version": 1,
            "post_id": post_id,
            "revision": version,
            "created_at": iso(self.now),
            "expires_at": iso(self.now + timedelta(days=3)),
            "ready": ready,
            "images": [],
        }
        for index in range(images):
            name = f"images/image{index}.png"
            manifest["images"].append({"path": name, "alt_text": f"用户图片说明 {index}"})
            self.put(prefix + name, image_bytes(("red", "blue", "yellow", "green")[index]))
        self.put(prefix + "manifest.json", encoded(manifest).encode())
        self.put(prefix + "post.md", text.encode())
        self.commit()
        return post_id

    def transport(self, method, url, headers, raw, _limit):
        if (
            not (url.startswith(API + "/git/") or url in (API, "https://api.github.com/graphql"))
            or headers.get("Authorization") != "Bearer fixture-read"
        ):
            raise AssertionError(
                "The client must use the fixed repository and injected private credential"
            )
        path = "/graphql" if url == "https://api.github.com/graphql" else url[len(API) :]
        payload = json.loads(raw) if raw is not None else None
        self.calls.append((method, path, payload))
        status = 200
        if path == "":
            result = {"full_name": "lesanderst2of-hash/x-", "node_id": "R_fixture"}
        elif path == "/git/ref/heads/" + BRANCH:
            result = {"object": {"sha": self.head}}
        elif method == "GET" and path.startswith("/git/commits/"):
            result = self.commits[path.rsplit("/", 1)[1]]
        elif method == "GET" and path.startswith("/git/trees/"):
            tree = path.rsplit("/", 1)[1].split("?")[0]
            result = {
                "sha": tree,
                "truncated": False,
                "tree": [{"path": name, **record} for name, record in self.trees[tree].items()],
            }
        elif method == "GET" and path.startswith("/git/blobs/"):
            oid = path.rsplit("/", 1)[1]
            data = self.blobs[oid]
            result = {
                "sha": oid,
                "encoding": "base64",
                "size": len(data),
                "content": base64.b64encode(data).decode(),
            }
        elif method == "POST" and path == "/git/trees":
            files = copy.deepcopy(self.trees[payload["base_tree"]])
            for item in payload["tree"]:
                if item["sha"] is not None:
                    raise AssertionError("Cleanup must only delete exact selected paths")
                files.pop(item["path"])
            tree = hashlib.sha1(encoded(files).encode()).hexdigest()
            self.trees[tree] = files
            result, status = {"sha": tree}, 201
        elif method == "POST" and path == "/git/commits":
            commit = hashlib.sha1(encoded(payload).encode()).hexdigest()
            self.commits[commit] = {
                "sha": commit,
                "tree": {"sha": payload["tree"]},
                "parents": [{"sha": value} for value in payload["parents"]],
            }
            result, status = {"sha": commit}, 201
        elif method == "POST" and path == "/graphql":
            value = payload["variables"]["input"]
            update = value["refUpdates"][0]
            if (
                update["force"] is not False
                or update["name"] != "refs/heads/postbox"
                or value["repositoryId"] != "R_fixture"
            ):
                raise AssertionError("Never force-push the inbox")
            if self.concurrent_head:
                self.head = self.concurrent_head
            if self.patch_conflict or self.head != update["beforeOid"]:
                return 200, b'{"errors":[{"type":"UNPROCESSABLE"}]}'
            self.head = update["afterOid"]
            self.tree = self.commits[self.head]["tree"]["sha"]
            self.files = copy.deepcopy(self.trees[self.tree])
            if self.patch_timeout:
                raise TimeoutError("Do not persist or print this fixture transport message")
            result = {"data": {"updateRefs": {"clientMutationId": value["clientMutationId"]}}}
        else:
            raise AssertionError("Unexpected GitHub API operation")
        return status, encoded(result).encode()

    def client(self):
        return GitHubClient("fixture-read", transport=self.transport)


class HostingFixture:
    def __init__(self):
        self.uploads, self.verifications = [], []

    def upload(self, store, asset, *, expires_at, now):
        store.read(asset, now=now)
        self.uploads.append(asset["sha256"])
        return {
            **asset,
            "hosting_status": "verified",
            "public_url": "https://media.example/central-media/" + asset["storage_key"],
        }

    def verify(self, store, asset, *, scheduled_for, now):
        store.verify(asset, now=now)
        if asset.get("hosting_status") != "verified" or scheduled_for >= datetime.fromisoformat(
            asset["expires_at"]
        ):
            raise PostboxError("fixture_hosting_expired")
        self.verifications.append(scheduled_for)
        return {"fingerprint": asset["sha256"]}


class PostboxTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.db = Database("sqlite:///:memory:", initialize=True)
        self.addCleanup(self.db.close)
        self.control = Control(self.db)
        self.control.initialize_local()
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["postbox"].update(enabled=True, auto_accept=False, cleanup_after_upload=False)
        self.set_config()
        for module in ("global", "postbox"):
            self.control.set_switch(
                module=module,
                paused=False,
                expected_revision=1,
                operation_id=str(uuid.uuid4()),
                actor=OWNER,
                now=NOW,
            )
        self.media = LocalMediaStore(self.root / "media")
        self.host = HostingFixture()
        self.store = Store(self.db, media_store=self.media, hosting=self.host, environ={})
        self.store.initialize_local()
        self.git = GitFixture()

    def set_config(self):
        before = self.control.config_state()["desired_version"]
        self.control.set_config(
            value=self.cfg,
            expected_version=before,
            operation_id=str(uuid.uuid4()),
            now=NOW,
            actor=OWNER,
        )
        self.version = before + 1
        self.control.apply_config(version=self.version, now=NOW)

    def run_sync(self, **kwargs):
        return sync(
            self.control,
            cfg=self.cfg,
            target=TARGET,
            clock=lambda: NOW,
            environ={},
            client=self.git.client(),
            media_store=self.media,
            hosting=self.host,
            **kwargs,
        )

    def accept(self, post_id, version=1):
        operation = self.control.enqueue_task(
            kind="approve_postbox",
            payload={"post_id": post_id, "expected_revision": version},
            operation_id=str(uuid.uuid4()),
            actor=OWNER,
            config_version=self.version,
            max_attempts=1,
            now=NOW,
        )
        task = self.control.claim(now=NOW, kinds=["approve_postbox"])
        self.assertEqual(task["id"], operation["task_id"])
        result = self.store.accept(
            post_id,
            version,
            target=TARGET,
            owner=OWNER,
            config_version=self.version,
            now=NOW,
            command_task_id=task["id"],
            lease_token=task["lease_token"],
        )
        self.control.finish_result(
            task_id=task["id"], lease_token=task["lease_token"], now=NOW, result=result
        )
        return self.db.one("SELECT * FROM posts WHERE id=?", (result["core_post_id"],))

    def published(self, post):
        remote_id = "remote-proof-" + post["id"]
        self.db.execute(
            "UPDATE posts SET status='published',published_at=?,buffer_id=? WHERE id=?",
            (iso(NOW), remote_id, post["id"]),
        )
        self.assertTrue(
            self.db.record_published_receipt(
                post["id"],
                sent_post(post, remote_id, NOW),
                NOW,
                channel_id=TARGET["channel_id"],
                account_id=TARGET["account_id"],
            )
        )

    def pipeline(self):
        return SimpleNamespace(
            db=self.db,
            publisher=SimpleNamespace(_x_account_id=TARGET["account_id"], channel="channel"),
        )

    def test_exact_text_snapshot_and_rescan_are_idempotent(self):
        text = "  用户原文不修剪。\n\n#原样\n"
        post_id = self.git.post(text=text)
        result = self.run_sync()
        self.assertEqual((result["imported"], result["accepted"]), (1, 0))
        self.assertEqual(self.store.detail(post_id)["text"], text)
        self.git.put("README.md", b"Unrelated commit")
        self.git.commit()
        self.assertEqual(self.run_sync()["imported"], 0)
        self.assertEqual(self.db.one("SELECT count(*) AS n FROM central_postbox_items")["n"], 1)
        self.assertEqual(self.db.one("SELECT count(*) AS n FROM posts")["n"], 0)

    def test_unchanged_images_need_only_three_snapshot_reads_after_unrelated_head_moves(self):
        self.cfg["postbox"]["cleanup_after_upload"] = True
        self.set_config()
        for index in range(2):
            self.git.post(text="原文稿件 " + str(index), images=4)
        self.assertEqual(self.run_sync()["imported"], 2)
        self.assertEqual(sum("/git/blobs/" in path for _, path, _ in self.git.calls), 12)
        self.assertEqual(len(self.host.uploads), 8)
        for move in (False, True):
            if move:
                self.git.put("README.md", b"unrelated new commit")
                self.git.commit()
            self.git.calls.clear()
            with mock_patch(
                "xautoposter.github_postbox._prepare",
                side_effect=AssertionError("unchanged blobs must not be decoded"),
            ):
                result = self.run_sync(cleanup_client=self.git.client())
            self.assertEqual(
                (result["imported"], result["accepted"], result["cleanup"]), (0, 0, [])
            )
            self.assertEqual(len(self.git.calls), 3)
            self.assertTrue(
                all(
                    method == "GET" and "/git/blobs/" not in path
                    for method, path, _ in self.git.calls
                )
            )
            self.assertEqual(len(self.host.uploads), 8)
        self.assertEqual(self.db.rows("SELECT id FROM central_postbox_cleanup"), [])

    def test_snapshot_cache_survives_reopen_and_does_not_reimport_expired_old_items(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        path = self.root / "durable-snapshot.sqlite"
        disk = Database("sqlite:///" + str(path))
        self.db.conn.backup(disk.conn)
        disk.close()
        reopened = Database("sqlite:///" + str(path))
        self.addCleanup(reopened.close)
        self.git.calls.clear()
        later = NOW + timedelta(days=4)
        with mock_patch(
            "xautoposter.github_postbox._prepare",
            side_effect=AssertionError("durable snapshot must skip downloads"),
        ):
            result = sync(
                Control(reopened),
                cfg=self.cfg,
                target=TARGET,
                clock=lambda: later,
                environ={},
                client=self.git.client(),
                media_store=self.media,
                hosting=self.host,
            )
        self.assertEqual((result["imported"], result["accepted"]), (0, 0))
        self.assertEqual(len(self.git.calls), 3)
        self.assertEqual(Store(reopened).detail(post_id)["status"], "pending")
        self.assertEqual(len(self.host.uploads), 1)
        self.git.post(text="从未导入且已过期的新文件")
        with self.assertRaisesRegex(PostboxError, "postbox_content_expired"):
            sync(
                Control(reopened),
                cfg=self.cfg,
                target=TARGET,
                clock=lambda: later,
                environ={},
                client=self.git.client(),
                media_store=self.media,
                hosting=self.host,
            )

    def test_unchanged_failed_or_unknown_hosting_is_neither_retried_nor_marked_verified(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        for state in ("failed", "uncertain", "running"):
            self.db.execute(
                "UPDATE central_postbox_items SET hosting_state=?,hosted_json=NULL,hosting_error='preserved_failure' WHERE post_id=?",
                (state, post_id),
            )
            self.git.calls.clear()
            with (
                self.subTest(state=state),
                mock_patch.object(
                    self.host, "upload", side_effect=AssertionError("side effect must not replay")
                ),
            ):
                result = self.run_sync()
            self.assertEqual((result["imported"], result["accepted"]), (0, 0))
            row = self.db.one(
                "SELECT hosting_state,hosted_json,hosting_error FROM central_postbox_items WHERE post_id=?",
                (post_id,),
            )
            self.assertEqual(
                row,
                {"hosting_state": state, "hosted_json": None, "hosting_error": "preserved_failure"},
            )
            self.assertEqual(len(self.git.calls), 3)
        self.assertEqual(len(self.host.uploads), 1)

    def test_changed_blob_or_metadata_requires_full_validation_and_cannot_rewrite_revision(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        prefix = "inbox/" + post_id + "/"
        original_files = copy.deepcopy(self.git.files)
        for change in ("image", "size", "extra_path"):
            self.git.files = copy.deepcopy(original_files)
            if change == "image":
                self.git.put(prefix + "images/image0.png", image_bytes("blue"))
            elif change == "size":
                self.git.files[prefix + "post.md"]["size"] += 1
            else:
                self.git.put(prefix + "images/unlisted.png", image_bytes())
            self.git.commit()
            self.git.calls.clear()
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(
                    PostboxError,
                    "postbox_unlisted_files"
                    if change == "extra_path"
                    else "postbox_revision_conflict",
                ),
            ):
                self.run_sync()
            self.assertEqual(sum("/git/blobs/" in path for _, path, _ in self.git.calls), 3)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM central_postbox_items")["n"], 1)

    def test_force_forward_and_backward_heads_use_latest_revision_files_not_head_cache(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        old_head = self.git.head
        self.git.post(post_id=post_id, version=2, images=1, text="第二版原文")
        self.git.calls.clear()
        self.assertEqual(self.run_sync()["imported"], 1)
        new_head = self.git.head
        self.assertEqual(sum("/git/blobs/" in path for _, path, _ in self.git.calls), 3)
        self.git.head = old_head
        self.git.calls.clear()
        with self.assertRaisesRegex(PostboxError, "postbox_revision_regressed"):
            self.run_sync()
        self.assertEqual(sum("/git/blobs/" in path for _, path, _ in self.git.calls), 3)
        self.git.head = new_head
        self.git.calls.clear()
        self.assertEqual(self.run_sync()["imported"], 0)
        self.assertEqual(len(self.git.calls), 3)
        self.assertEqual(self.store.detail(post_id)["revision"], 2)

    def test_manifest_ready_and_explicit_auto_policy_both_required(self):
        self.cfg["postbox"]["auto_accept"] = True
        self.set_config()
        first = self.git.post(ready=False)
        second = self.git.post(text="另一条明确完成的稿件", ready=True)
        result = self.run_sync()
        self.assertEqual((result["imported"], result["accepted"]), (2, 1))
        self.assertEqual(self.store.detail(first)["status"], "pending")
        post = self.db.one("SELECT * FROM posts WHERE review_mode='github_postbox'")
        self.assertEqual(json.loads(post["evidence_json"])["github_postbox"]["post_id"], second)
        self.assertIsNone(approval_reason(self.pipeline(), post, NOW))

    def test_manual_owner_proof_accepts_without_source_or_model_audit(self):
        post_id = self.git.post(ready=False)
        self.run_sync()
        with self.assertRaises(PostboxError):
            self.store.accept(
                post_id, 1, target=TARGET, owner=OWNER, config_version=self.version, now=NOW
            )
        post = self.accept(post_id)
        self.assertEqual(post["review_mode"], "github_postbox")
        self.assertIsNone(post["quality_score"])
        self.assertIsNone(post["value_score"])
        self.assertEqual(set(json.loads(post["evidence_json"])), {"github_postbox"})
        self.assertIsNone(approval_reason(self.pipeline(), post, NOW))
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM api_usage")["n"], 0)

    def test_expired_wrong_actor_cancelled_and_wrong_lease_owner_proofs_rejected(self):
        post_id = self.git.post()
        self.run_sync()
        self.control.enqueue_task(
            kind="approve_postbox",
            payload={"post_id": post_id, "expected_revision": 1},
            operation_id=str(uuid.uuid4()),
            actor=OWNER,
            config_version=self.version,
            max_attempts=1,
            now=NOW,
        )
        task = self.control.claim(now=NOW, kinds=["approve_postbox"])
        for patch in (
            {"owner": "intruder@example.com"},
            {"lease_token": str(uuid.uuid4())},
            {"now": NOW + timedelta(minutes=6)},
        ):
            values = (
                dict(
                    target=TARGET,
                    owner=OWNER,
                    config_version=self.version,
                    now=NOW,
                    command_task_id=task["id"],
                    lease_token=task["lease_token"],
                )
                | patch
            )
            with self.subTest(patch=patch), self.assertRaises(PostboxError):
                self.store.accept(post_id, 1, **values)
        self.db.execute("UPDATE central_tasks SET cancel_requested=1 WHERE id=?", (task["id"],))
        with self.assertRaises(PostboxError):
            self.store.accept(
                post_id,
                1,
                target=TARGET,
                owner=OWNER,
                config_version=self.version,
                now=NOW,
                command_task_id=task["id"],
                lease_token=task["lease_token"],
            )
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM posts")["n"], 0)

    def test_four_real_images_use_hosted_urls_and_keep_owner_alt(self):
        post_id = self.git.post(images=4)
        self.run_sync()
        post = self.accept(post_id)
        result = delivery_assets(
            self.db, post, NOW + timedelta(days=1), NOW, media_store=self.media, hosting=self.host
        )
        self.assertEqual(len(result), 4)
        self.assertEqual(
            [item["alt_text"] for item in result], [f"用户图片说明 {i}" for i in range(4)]
        )
        self.assertTrue(all(item["url"].startswith("https://media.example/") for item in result))
        self.assertIsNone(approval_reason(self.pipeline(), post, NOW))
        self.assertEqual(len(self.host.uploads), 4)
        self.assertTrue(
            all(item["source"] == "user_supplied" for item in self.store.detail(post_id)["images"])
        )

    def test_image_failure_never_creates_text_only_post(self):
        post_id = self.git.post(images=1)
        self.host.upload = lambda *_a, **_k: (_ for _ in ()).throw(
            PostboxError("fixture_unknown", unknown=True)
        )
        with self.assertRaises(PostboxError) as raised:
            self.run_sync()
        self.assertTrue(raised.exception.unknown)
        with self.assertRaisesRegex(PostboxError, "postbox_hosting_requires_review"):
            self.accept(post_id)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM posts")["n"], 0)
        self.assertEqual(self.store.detail(post_id)["status"], "pending")
        self.assertEqual(self.store.detail(post_id)["hosting_state"], "uncertain")

    def test_imported_preview_is_verified_before_owner_accept_and_no_reupload(self):
        post_id = self.git.post(images=1, ready=False)
        self.run_sync()
        detail = self.store.detail(post_id)
        self.assertEqual(detail["status"], "pending")
        self.assertEqual(detail["hosting_state"], "verified")
        self.assertTrue(
            detail["hosted_images"][0]["asset"]["public_url"].startswith("https://media.example/")
        )
        self.assertIsNone(detail["images"][0]["asset"]["public_url"])
        self.assertEqual(len(self.host.uploads), 1)
        self.accept(post_id)
        self.assertEqual(len(self.host.uploads), 1)

    def test_same_revision_changed_bytes_fail_without_overwrite(self):
        post_id = self.git.post()
        self.run_sync()
        before = self.store.detail(post_id)
        self.git.put("inbox/" + post_id + "/post.md", b"changed")
        self.git.commit()
        with self.assertRaisesRegex(PostboxError, "postbox_revision_conflict"):
            self.run_sync()
        self.assertEqual(self.store.detail(post_id)["content_hash"], before["content_hash"])

    def test_new_revision_cannot_mutate_existing_queued_or_publish_twice(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.db.execute(
            "UPDATE posts SET status='queued',buffer_id='already-buffer' WHERE id=?", (post["id"],)
        )
        self.git.post(post_id=post_id, version=2, text="修改后的新版本")
        self.run_sync()
        with self.assertRaisesRegex(PostboxError, "postbox_previous_publication_exists"):
            self.accept(post_id, 2)
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM posts")["n"], 1)
        self.assertEqual(
            self.db.one("SELECT text FROM posts WHERE id=?", (post["id"],))["text"], post["text"]
        )

    def test_target_text_and_policy_tamper_block_publication(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.assertIsNotNone(
            approval_reason(
                SimpleNamespace(
                    db=self.db, publisher=SimpleNamespace(_x_account_id="other", channel="channel")
                ),
                post,
                NOW,
            )
        )
        self.assertIsNotNone(approval_reason(self.pipeline(), {**post, "text": "changed"}, NOW))
        self.cfg["postbox"]["max_weighted_length"] = 270
        self.set_config()
        self.assertIsNotNone(approval_reason(self.pipeline(), post, NOW))

    def test_forged_image_or_owner_binding_fails_even_when_row_and_core_marker_agree(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        post = self.accept(post_id)
        marker = json.loads(post["evidence_json"])["github_postbox"]
        marker["images"][0]["alt_text"] = "forged"
        self.db.execute(
            "UPDATE central_postbox_items SET accepted_json=? WHERE post_id=?",
            (encoded(marker), post_id),
        )
        self.assertIsNotNone(
            approval_reason(
                self.pipeline(), {**post, "evidence_json": encoded({"github_postbox": marker})}, NOW
            )
        )

    def test_paused_or_pending_configuration_performs_no_github_read(self):
        self.git.post()
        self.control.set_switch(
            module="postbox",
            paused=True,
            expected_revision=2,
            operation_id=str(uuid.uuid4()),
            actor=OWNER,
            now=NOW,
        )
        with self.assertRaisesRegex(PostboxError, "postbox_paused"):
            self.run_sync()
        self.assertEqual(self.git.calls, [])

    def test_guard_is_checked_between_snapshot_requests(self):
        self.git.post()
        calls = []

        def guard():
            calls.append(1)
            return len(calls) < 3

        with self.assertRaises(PostboxError):
            self.run_sync(guard=guard)
        self.assertLess(len(self.git.calls), 3)

    def test_manifest_rejects_authority_fields_paths_nonbinary_and_unlisted_files(self):
        post_id = self.git.post()
        prefix = "inbox/" + post_id + "/"
        original = json.loads(self.git.blobs[self.git.files[prefix + "manifest.json"]["sha"]])
        for patch in (
            {"target": TARGET},
            {"due_at": iso(NOW)},
            {"images": [{"path": "../other.png", "alt_text": "a"}]},
        ):
            self.git.put(prefix + "manifest.json", encoded(original | patch).encode())
            self.git.commit()
            with self.subTest(patch=patch), self.assertRaises(PostboxError):
                self.run_sync()
        self.git.put(prefix + "manifest.json", encoded(original).encode())
        self.git.put(prefix + "other.txt", b"not listed")
        self.git.commit()
        with self.assertRaisesRegex(PostboxError, "postbox_unlisted_files"):
            self.run_sync()

    def test_secret_overlength_broken_utf8_and_lfs_are_rejected(self):
        post_id = self.git.post()
        path = "inbox/" + post_id + "/post.md"
        for raw in (
            b"Bearer " + b"sk-" + b"a" * 32,
            "字" * 200,
            b"\xff",
            b"version https://git-lfs.github.com/spec/v1\noid sha256:abc",
        ):
            if isinstance(raw, str):
                raw = raw.encode()
            self.git.put(path, raw)
            self.git.commit()
            with self.subTest(size=len(raw)), self.assertRaises(PostboxError):
                self.run_sync()
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM central_postbox_items")["n"], 0)

    def test_symlink_submodule_and_incomplete_tree_are_refused(self):
        self.git.post()
        for mode, kind in (("120000", "blob"), ("160000", "commit")):
            self.git.put("bad-entry", b"elsewhere", mode=mode, kind=kind)
            self.git.commit()
            with (
                self.subTest(mode=mode),
                self.assertRaisesRegex(PostboxError, "github_unsupported_tree_entry"),
            ):
                self.git.client().snapshot()
        self.git.files.pop("bad-entry")
        self.git.commit()
        real = self.git.transport

        def truncated(*args):
            status, raw = real(*args)
            value = json.loads(raw)
            if "truncated" in value:
                value["truncated"] = True
            return status, encoded(value).encode()

        with self.assertRaisesRegex(PostboxError, "github_incomplete_tree"):
            GitHubClient("fixture-read", transport=truncated).snapshot()

    def test_blob_size_hash_and_encoding_are_independently_verified(self):
        self.git.post()
        oid = next(iter(self.git.blobs))
        real = self.git.transport
        for patch in (
            {"sha": "a" * 40},
            {"size": 999999},
            {"content": "invalid@"},
            {"encoding": "utf8"},
        ):

            def corrupt(*args):
                status, raw = real(*args)
                return status, encoded(json.loads(raw) | patch).encode()

            with (
                self.subTest(patch=patch),
                self.assertRaisesRegex(PostboxError, "github_blob_hash_mismatch"),
            ):
                GitHubClient("fixture-read", transport=corrupt).blob(oid)

    def test_cleanup_only_after_new_successful_batch_and_published_receipt(self):
        self.cfg["postbox"]["cleanup_after_upload"] = True
        self.set_config()
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.assertEqual(self.run_sync(cleanup_client=self.git.client())["cleanup"], [])
        other = self.git.post(text="触发下一次成功批次的新稿件")
        result = self.run_sync(cleanup_client=self.git.client())
        self.assertEqual(result["cleanup"][0]["state"], "succeeded")
        self.assertFalse(any(p.startswith("inbox/" + post_id + "/") for p in self.git.files))
        self.assertTrue(any(p.startswith("inbox/" + other + "/") for p in self.git.files))
        self.assertEqual(self.store.detail(post_id)["text"], post["text"])
        self.assertEqual(
            self.db.one("SELECT status FROM posts WHERE id=?", (post["id"],))["status"], "published"
        )
        from xautoposter.delivery_receipts import read_receipt
        from xautoposter.github_postbox import fingerprint

        saved = self.db.one("SELECT * FROM posts WHERE id=?", (post["id"],))
        cleanup = self.db.one("SELECT publication_json FROM central_postbox_cleanup")
        self.assertEqual(
            json.loads(cleanup["publication_json"])["delivery_receipt_hash"],
            fingerprint(read_receipt(saved, TARGET["account_id"], now=NOW)),
        )

    def test_published_status_without_valid_saved_delivery_receipt_never_cleans(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.db.execute(
            "UPDATE posts SET status='published',published_at=?,buffer_id=? WHERE id=?",
            (iso(NOW), "remote-proof-" + post["id"], post["id"]),
        )
        client = self.git.client()
        self.assertEqual(
            cleanup_published(self.store, client.snapshot(), client, target=TARGET, now=NOW), []
        )
        self.assertEqual(self.db.rows("SELECT id FROM central_postbox_cleanup"), [])
        self.assertFalse(any(call[0] != "GET" for call in self.git.calls))
        self.published(post)
        evidence = json.loads(
            self.db.one("SELECT evidence_json FROM posts WHERE id=?", (post["id"],))[
                "evidence_json"
            ]
        )
        for field, value in (
            ("channel_id", "other-channel"),
            ("buffer_id", "wrong-remote"),
            ("observed_at", iso(NOW + timedelta(seconds=1))),
            ("published_at", iso(NOW - timedelta(seconds=1))),
            ("account_id", "12345"),
            ("text_hash", "0" * 64),
        ):
            with self.subTest(field=field):
                changed = copy.deepcopy(evidence)
                changed["delivery_receipt"][field] = value
                self.db.execute(
                    "UPDATE posts SET evidence_json=? WHERE id=?", (encoded(changed), post["id"])
                )
                self.assertEqual(
                    cleanup_published(
                        self.store, client.snapshot(), client, target=TARGET, now=NOW
                    ),
                    [],
                )
        self.assertFalse(any(call[0] != "GET" for call in self.git.calls))
        self.assertEqual(self.db.rows("SELECT id FROM central_postbox_cleanup"), [])

    def test_cleanup_binds_saved_receipt_again_before_ref_mutation(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        client = self.git.client()
        original = client.prepare_removal

        def remove_receipt_after_preparation(*args):
            proposed = original(*args)
            current = self.db.one("SELECT evidence_json FROM posts WHERE id=?", (post["id"],))
            evidence = json.loads(current["evidence_json"])
            del evidence["delivery_receipt"]
            self.db.execute(
                "UPDATE posts SET evidence_json=? WHERE id=?", (encoded(evidence), post["id"])
            )
            return proposed

        client.prepare_removal = remove_receipt_after_preparation
        result = cleanup_published(self.store, client.snapshot(), client, target=TARGET, now=NOW)
        self.assertEqual(result[0]["state"], "unavailable")
        self.assertFalse(any(call[1] == "/graphql" for call in self.git.calls))
        self.assertTrue(self.git.files)

    def test_cleanup_writer_missing_and_shared_images_are_not_silently_deleted(self):
        post_id = self.git.post(images=1)
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.git.post(text="另一个有共享图片的稿件", images=1)
        snapshot = self.git.client().snapshot()
        self.assertEqual(
            cleanup_published(self.store, snapshot, self.git.client(), target=TARGET, now=NOW), []
        )
        self.git.files = {
            p: r for p, r in self.git.files.items() if p.startswith("inbox/" + post_id + "/")
        }
        self.git.commit()
        result = cleanup_published(
            self.store, self.git.client().snapshot(), None, target=TARGET, now=NOW
        )
        self.assertEqual(result[0]["state"], "unavailable")
        self.assertTrue(self.git.files)

    def test_unknown_cleanup_is_reconciled_without_replaying_any_write(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.git.patch_timeout = True
        result = cleanup_published(
            self.store, self.git.client().snapshot(), self.git.client(), target=TARGET, now=NOW
        )
        self.assertEqual(result[0]["state"], "uncertain")
        writes = len([c for c in self.git.calls if c[0] != "GET"])
        reconcile_cleanup(self.store, self.git.client().snapshot(), now=NOW)
        self.assertEqual(self.store.detail(post_id)["cleanup_status"], "succeeded")
        self.assertEqual(len([c for c in self.git.calls if c[0] != "GET"]), writes)

    def test_cleanup_unknown_receipt_survives_a_real_sqlite_reopen(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.git.patch_timeout = True
        cleanup_published(
            self.store, self.git.client().snapshot(), self.git.client(), target=TARGET, now=NOW
        )
        database_path = self.root / "restart.sqlite"
        disk = Database("sqlite:///" + str(database_path))
        self.db.conn.backup(disk.conn)
        disk.close()
        reopened = Database("sqlite:///" + str(database_path))
        self.addCleanup(reopened.close)
        recovered = Store(reopened)
        self.assertEqual(recovered.detail(post_id)["cleanup_status"], "uncertain")
        writes = len([c for c in self.git.calls if c[0] != "GET"])
        reconcile_cleanup(recovered, self.git.client().snapshot(), now=NOW)
        self.assertEqual(recovered.detail(post_id)["cleanup_status"], "succeeded")
        self.assertEqual(len([c for c in self.git.calls if c[0] != "GET"]), writes)

    def test_cleanup_rechecks_actual_publication_binding_before_ref_mutation(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        client = self.git.client()
        original = client.prepare_removal

        def change_after_preparation(*args):
            proposed = original(*args)
            self.db.execute(
                "UPDATE posts SET buffer_id='different-remote' WHERE id=?", (post["id"],)
            )
            return proposed

        client.prepare_removal = change_after_preparation
        result = cleanup_published(self.store, client.snapshot(), client, target=TARGET, now=NOW)
        self.assertEqual(result[0]["state"], "unavailable")
        self.assertEqual(len([call for call in self.git.calls if call[1] == "/graphql"]), 0)
        self.assertTrue(self.git.files)

    def test_cleanup_never_touches_revised_unknown_or_unpublished_posts(self):
        for status in ("ready", "queued", "sending", "uncertain", "failed"):
            with self.subTest(status=status):
                post_id = self.git.post(text="独立稿件 " + status)
                self.run_sync()
                post = self.accept(post_id)
                self.db.execute("UPDATE posts SET status=? WHERE id=?", (status, post["id"]))
        post_id = self.git.post(text="已发布但GitHub已改版本")
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.git.post(post_id=post_id, version=2, text="不准删除的新版本")
        before = len(self.git.files)
        result = cleanup_published(
            self.store, self.git.client().snapshot(), self.git.client(), target=TARGET, now=NOW
        )
        self.assertEqual(result, [])
        self.assertEqual(len(self.git.files), before)

    def test_cleanup_nonfastforward_preserves_concurrent_head(self):
        post_id = self.git.post()
        self.run_sync()
        post = self.accept(post_id)
        self.published(post)
        self.git.patch_conflict = True
        before = self.git.head
        result = cleanup_published(
            self.store, self.git.client().snapshot(), self.git.client(), target=TARGET, now=NOW
        )
        self.assertEqual(result[0]["state"], "conflict")
        self.assertEqual(self.git.head, before)
        self.assertTrue(self.git.files)

    def test_later_new_batches_retry_definitive_missing_writer_and_conflicts_with_new_receipts(
        self,
    ):
        self.cfg["postbox"]["cleanup_after_upload"] = True
        self.set_config()
        for cause in ("missing_writer", "conflict"):
            with self.subTest(cause=cause):
                post_id = self.git.post(text="旧已发布 " + cause)
                self.run_sync()
                post = self.accept(post_id)
                self.published(post)
                self.git.post(text="第一次新批次 " + cause)
                self.git.patch_conflict = cause == "conflict"
                first = self.run_sync(
                    cleanup_client=self.git.client() if cause == "conflict" else None
                )
                self.assertEqual(
                    first["cleanup"][0]["state"],
                    "conflict" if cause == "conflict" else "unavailable",
                )
                self.git.patch_conflict = False
                self.git.post(text="恢复权限后新批次 " + cause)
                second = self.run_sync(cleanup_client=self.git.client())
                self.assertEqual(second["cleanup"][0]["state"], "succeeded")
                receipts = self.db.rows(
                    "SELECT id,attempt,status FROM central_postbox_cleanup WHERE post_id=? ORDER BY attempt",
                    (post_id,),
                )
                self.assertEqual([row["attempt"] for row in receipts], [1, 2])
                self.assertNotEqual(receipts[0]["id"], receipts[1]["id"])
                self.assertEqual(self.store.detail(post_id)["cleanup_status"], "succeeded")

    def test_atomic_before_oid_refuses_concurrent_forward_and_force_rewind(self):
        self.git.post()
        ancestor = self.git.head
        self.git.put("README.md", b"current expected head")
        self.git.commit()
        expected = self.git.head
        snapshot = self.git.client().snapshot()
        proposed = self.git.client().prepare_removal(
            list(snapshot["files"])[:1], expected, str(uuid.uuid4())
        )
        self.git.put("README.md", b"concurrent forward")
        self.git.commit()
        forward = self.git.head
        for race in (forward, ancestor):
            self.git.head = expected
            self.git.concurrent_head = race
            with self.subTest(race=race), self.assertRaisesRegex(PostboxError, "github_conflict"):
                self.git.client().advance(expected, proposed)
            self.assertEqual(self.git.head, race)
        self.assertEqual(len([call for call in self.git.calls if call[0] == "PATCH"]), 0)

    def test_reject_requires_owner_task_and_never_creates_inventory(self):
        post_id = self.git.post()
        self.run_sync()
        with self.assertRaises(PostboxError):
            self.store.reject(post_id, 1, owner=OWNER, now=NOW)
        self.control.enqueue_task(
            kind="reject_postbox",
            payload={"post_id": post_id, "expected_revision": 1},
            operation_id=str(uuid.uuid4()),
            actor=OWNER,
            config_version=self.version,
            max_attempts=1,
            now=NOW,
        )
        task = self.control.claim(now=NOW, kinds=["reject_postbox"])
        self.assertEqual(
            self.store.reject(
                post_id,
                1,
                owner=OWNER,
                now=NOW,
                command_task_id=task["id"],
                lease_token=task["lease_token"],
            )["status"],
            "rejected",
        )
        self.assertEqual(self.db.one("SELECT COUNT(*) AS n FROM posts")["n"], 0)

    def test_constructor_and_closed_policy_do_not_request_github_or_create_inventory(self):
        self.cfg["postbox"]["enabled"] = False
        self.set_config()
        result = self.run_sync()
        self.assertEqual(result["status"], "disabled")
        self.assertEqual(self.git.calls, [])


@unittest.skipUnless(
    os.environ.get("TEST_DATABASE_URL") and importlib.util.find_spec("psycopg"),
    "Needs disposable loopback PostgreSQL TEST_DATABASE_URL",
)
class PostboxPostgresTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict
        from test_central_runtime_postgres import postgres_uri
        from xautoposter.central_runtime import validate_worker_role

        self.psycopg, self.sql = psycopg, sql
        url = os.environ["TEST_DATABASE_URL"]
        parts = urlsplit(url)
        if (
            parts.scheme not in ("postgres", "postgresql")
            or parts.hostname not in ("127.0.0.1", "localhost")
            or "test" not in parts.path
        ):
            self.fail("Only a disposable loopback test database is accepted")
        params = conninfo_to_dict(url)
        if (
            params.get("service")
            or params.get("servicefile")
            or params.get("hostaddr", "127.0.0.1") != "127.0.0.1"
        ):
            self.fail("No remote connection overrides are accepted")
        self.cluster = psycopg.connect(url, autocommit=True)
        self.addCleanup(self.cluster.close)
        if not self.cluster.execute(
            "SELECT rolsuper FROM pg_roles WHERE rolname=current_user"
        ).fetchone()[0]:
            self.skipTest("Needs the disposable cluster administrator")
        self.database = "postbox_test_" + uuid.uuid4().hex
        self.roles = (
            "xcontrol_reader",
            "xcontrol_operator",
            "xcontrol_worker",
            "xcontrol_manager",
            "xstudio_reader",
            "xstudio_editor",
            "xstudio_reviewer",
        )
        existing = {r[0] for r in self.cluster.execute("SELECT rolname FROM pg_roles")}
        self.created_roles = set(self.roles) - existing
        self.logins, self.connections = [], []
        self.cluster.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(self.database))
        )
        self.addCleanup(self.cleanup)
        params["dbname"] = self.database
        self.admin = Database(postgres_uri(params), initialize=True)
        self.connections.append(self.admin)
        self.assertTrue(self.admin.pg)
        root = Path(__file__).resolve().parents[1]
        for name in (
            "central-control-install.sql",
            "content-workbench-install.sql",
            "central-content-install.sql",
            "central-manager-install.sql",
            "central-postbox-install.sql",
        ):
            self.admin.conn.execute((root / "sql" / name).read_text(), prepare=False)
        self.install = (root / "sql/central-postbox-install.sql").read_text()
        self.admin.conn.execute(self.install, prepare=False)
        self.private = tempfile.TemporaryDirectory()
        self.addCleanup(self.private.cleanup)
        self.media = LocalMediaStore(Path(self.private.name).resolve() / "images")
        self.host = HostingFixture()
        self.worker = self.login(params, "xcontrol_worker", postgres_uri)
        validate_worker_role(self.worker)
        self.operator = self.login(params, "xcontrol_operator", postgres_uri)
        self.operator.execute("SET ROLE xcontrol_operator")
        self.reader = self.login(params, "xcontrol_reader", postgres_uri)
        self.reader.execute("SET ROLE xcontrol_reader")
        self.control, self.owner = Control(self.worker), Control(self.operator)
        self.cfg = copy.deepcopy(DEFAULT_CONFIG)
        self.cfg["postbox"].update(enabled=True, auto_accept=False, cleanup_after_upload=False)
        self.now = datetime.now(UTC)
        self.owner.set_config(
            value=self.cfg,
            expected_version=1,
            actor=OWNER,
            operation_id=str(uuid.uuid4()),
            now=self.now,
        )
        self.control.apply_config(version=2, now=self.now)
        for module in ("global", "postbox"):
            self.owner.set_switch(
                module=module,
                paused=False,
                expected_revision=1,
                actor=OWNER,
                operation_id=str(uuid.uuid4()),
                now=self.now,
            )
        self.store = Store(self.worker, media_store=self.media, hosting=self.host, environ={})
        self.git = GitFixture(self.now)

    def login(self, params, role, uri):
        name, password = "postbox_login_" + uuid.uuid4().hex, uuid.uuid4().hex
        self.cluster.execute(
            self.sql.SQL(
                "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                "NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD {}"
            ).format(self.sql.Identifier(name), self.sql.Literal(password))
        )
        self.logins.append(name)
        self.cluster.execute(
            self.sql.SQL("GRANT {} TO {}").format(
                self.sql.Identifier(role), self.sql.Identifier(name)
            )
        )
        db = Database(uri(params | {"user": name, "password": password}))
        self.connections.append(db)
        return db

    def cleanup(self):
        for db in reversed(self.connections):
            db.close()
        self.cluster.execute(
            self.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(self.sql.Identifier(self.database))
        )
        for role in self.logins:
            self.cluster.execute(self.sql.SQL("DROP ROLE {}").format(self.sql.Identifier(role)))
        for role in self.created_roles:
            self.cluster.execute(
                self.sql.SQL("DROP ROLE IF EXISTS {}").format(self.sql.Identifier(role))
            )

    def denied(self, db, statement, parameters=()):
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            with db.transaction():
                db.execute(statement, parameters)

    def import_one(self):
        post_id = self.git.post()
        result = sync(
            self.control,
            cfg=self.cfg,
            target=TARGET,
            clock=lambda: self.now,
            client=self.git.client(),
            media_store=self.media,
            hosting=self.host,
            environ={},
        )
        self.assertEqual(result["imported"], 1)
        return post_id

    def test_actual_restricted_login_import_manual_accept_and_cleanup_receipt(self):
        post_id = self.import_one()
        self.owner.enqueue_task(
            kind="approve_postbox",
            payload={"post_id": post_id, "expected_revision": 1},
            actor=OWNER,
            config_version=2,
            max_attempts=1,
            operation_id=str(uuid.uuid4()),
            now=self.now,
        )
        task = self.control.claim(now=self.now, kinds=["approve_postbox"])
        result = self.store.accept(
            post_id,
            1,
            target=TARGET,
            owner=OWNER,
            config_version=2,
            now=self.now,
            command_task_id=task["id"],
            lease_token=task["lease_token"],
        )
        self.control.finish_result(
            task_id=task["id"], lease_token=task["lease_token"], now=self.now, result=result
        )
        post = self.worker.one(
            "SELECT * FROM xautoposter.posts WHERE id=?", (result["core_post_id"],)
        )
        pipeline = SimpleNamespace(
            db=self.worker,
            publisher=SimpleNamespace(_x_account_id=TARGET["account_id"], channel="channel"),
        )
        self.assertIsNone(approval_reason(pipeline, post, self.now))
        self.admin.execute(
            "UPDATE xautoposter.posts SET status='published',published_at=?,buffer_id='pg-native-proof' WHERE id=?",
            (iso(self.now), post["id"]),
        )
        self.assertTrue(
            self.worker.record_published_receipt(
                post["id"],
                sent_post(post, "pg-native-proof", self.now),
                self.now,
                channel_id=TARGET["channel_id"],
                account_id=TARGET["account_id"],
            )
        )
        outcome = cleanup_published(
            self.store, self.git.client().snapshot(), self.git.client(), target=TARGET, now=self.now
        )
        self.assertEqual(outcome[0]["state"], "succeeded")
        proof = self.reader.one(
            "SELECT status,publication_json FROM xcontrol.central_postbox_cleanup WHERE id=?",
            (outcome[0]["id"],),
        )
        self.assertEqual(proof["status"], "succeeded")
        self.assertEqual(json.loads(proof["publication_json"])["buffer_id"], "pg-native-proof")
        self.assertEqual(
            self.reader.one(
                "SELECT text FROM xcontrol.central_postbox_items WHERE post_id=?", (post_id,)
            )["text"],
            post["text"],
        )
        policies = self.admin.rows(
            "SELECT relname,relrowsecurity,relforcerowsecurity FROM pg_class WHERE relname IN ('central_postbox_items','central_postbox_sync','central_postbox_cleanup')"
        )
        self.assertTrue(all(r["relrowsecurity"] and r["relforcerowsecurity"] for r in policies))

    def test_native_planner_persists_full_sync_receipt_executes_lease_and_reconciles_while_paused(
        self,
    ):
        from xautoposter.central_planner import plan
        from xautoposter.central_workflow import Workflow

        self.assertEqual(self.worker.one("SELECT current_user AS role")["role"], "xcontrol_worker")
        self.assertEqual(plan(self.control, clock=lambda: self.now)["enqueued"], 1)
        queued = self.worker.one("SELECT * FROM xcontrol.central_tasks")
        self.assertEqual(
            (
                queued["kind"],
                queued["actor"],
                queued["status"],
                queued["revision"],
                queued["attempt"],
                queued["config_version"],
                queued["max_attempts"],
            ),
            ("sync_postbox", "system:planner", "queued", 1, 0, 2, 1),
        )
        self.assertIsNone(queued["lease_token"])
        proof = self.worker.one(
            "SELECT o.kind AS operation_kind,o.response_json,a.kind AS audit_kind,a.actor,a.target_id "
            "FROM xcontrol.central_operations o JOIN xcontrol.central_audit a ON a.operation_id=o.id "
            "WHERE a.target_id=?",
            (queued["id"],),
        )
        self.assertEqual(proof["operation_kind"], "enqueue_task")
        self.assertEqual(proof["audit_kind"], "sync_postbox")
        self.assertEqual(proof["actor"], "system:planner")
        self.assertEqual(json.loads(proof["response_json"])["task_id"], queued["id"])
        self.assertEqual(
            self.worker.one(
                "SELECT COUNT(*) AS n FROM xcontrol.central_events WHERE code='task_queued' AND target_id=?",
                (queued["id"],),
            )["n"],
            1,
        )
        task = self.control.claim(now=self.now, kinds=["sync_postbox"], lease_seconds=300)
        self.assertEqual(task["id"], queued["id"])
        snapshot_path = Path(self.private.name) / "applied.json"
        snapshot_path.write_text(json.dumps({"version": 2, "configuration": self.cfg}))
        snapshot_path.chmod(0o600)
        workflow = Workflow(
            self.control,
            clock=lambda: self.now,
            config_path=snapshot_path,
            environ={
                "GITHUB_POSTBOX_READ_TOKEN": "fixture-read",
                "CENTRAL_POSTBOX_TARGET_JSON": json.dumps(TARGET),
            },
            gemini_factory=lambda *_a, **_k: self.fail("No paid model is allowed"),
            tikhub_factory=lambda *_a, **_k: self.fail("No collection provider is allowed"),
        )
        self.git.commit()  # Real empty commit/tree response, no blob or media work.
        with mock_patch("xautoposter.github_postbox.GitHubClient", return_value=self.git.client()):
            result = workflow.execute(task)
        finished = self.control.finish_result(
            task_id=task["id"], lease_token=task["lease_token"], now=self.now, result=result
        )
        self.assertEqual(
            (finished["status"], result["imported"], result["accepted"]), ("succeeded", 0, 0)
        )
        self.assertEqual(
            self.worker.one("SELECT status FROM xcontrol.central_postbox_sync")["status"],
            "succeeded",
        )
        self.assertTrue(all(method == "GET" for method, _, _ in self.git.calls))
        self.assertEqual(len(self.git.calls), 3)

        # A queued remote schedule needs read-only reconciliation even while
        # publication remains paused. Planning must never create a publisher job.
        post_id = str(uuid.uuid4())
        self.admin.execute(
            "INSERT INTO xautoposter.topics(id,label,created_at) VALUES(?,?,?)",
            (post_id, "native reconcile fixture", iso(self.now)),
        )
        self.admin.execute(
            "INSERT INTO xautoposter.posts(id,topic_id,text,text_hash,evidence_json,quality_score,value_score,"
            "generated_at,expires_at,due_at,buffer_id,status,run_id,updated_at) "
            "VALUES(?,?,?,?,'{}',90,90,?,?,?,?,'queued','native-planner',?)",
            (
                post_id,
                post_id,
                "existing remote fixture",
                uuid.uuid4().hex,
                iso(self.now),
                iso(self.now + timedelta(days=1)),
                iso(self.now + timedelta(hours=1)),
                "native-queued",
                iso(self.now),
            ),
        )
        before = self.worker.one(
            "SELECT status,due_at,buffer_id FROM xautoposter.posts WHERE id=?", (post_id,)
        )
        self.assertEqual(plan(self.control, clock=lambda: self.now)["enqueued"], 1)
        reconcile = self.worker.one("SELECT * FROM xcontrol.central_tasks WHERE kind='reconcile'")
        self.assertEqual(
            (
                reconcile["actor"],
                reconcile["status"],
                reconcile["config_version"],
                reconcile["max_attempts"],
            ),
            ("system:planner", "queued", 2, 1),
        )
        for table, condition in (
            ("central_audit", "kind='reconcile'"),
            ("central_events", "code='task_queued'"),
        ):
            self.assertEqual(
                self.worker.one(
                    f"SELECT COUNT(*) AS n FROM xcontrol.{table} WHERE target_id=? AND {condition}",
                    (reconcile["id"],),
                )["n"],
                1,
            )
        self.assertEqual(
            self.control.claim(now=self.now, kinds=["reconcile"])["id"], reconcile["id"]
        )
        self.assertTrue(
            self.worker.one("SELECT desired_paused FROM xcontrol.central_control WHERE id=1")[
                "desired_paused"
            ]
        )
        self.assertTrue(self.worker.paused()["paused"])
        self.assertEqual(
            self.worker.one(
                "SELECT COUNT(*) AS n FROM xcontrol.central_tasks WHERE kind='publish_inventory'"
            )["n"],
            0,
        )
        self.assertEqual(
            self.worker.one(
                "SELECT status,due_at,buffer_id FROM xautoposter.posts WHERE id=?", (post_id,)
            ),
            before,
        )
        # Extending planner scheduling does not grant owner approval authority.
        for kind, version in (("approve_postbox", 1), ("sync_postbox", 2)):
            self.denied(
                self.worker,
                "INSERT INTO xcontrol.central_tasks(id,kind,status,revision,attempt,created_at,updated_at,"
                "actor,payload_json,config_version,max_attempts) VALUES(?,?,'queued',?,0,?,?,'system:planner',?,2,1)",
                (
                    str(uuid.uuid4()),
                    kind,
                    version,
                    iso(self.now),
                    iso(self.now),
                    json.dumps({"post_id": post_id, "expected_revision": 1})
                    if kind == "approve_postbox"
                    else "{}",
                ),
            )

    def test_native_roles_cannot_edit_content_forge_owner_or_delete_receipts(self):
        post_id = self.import_one()
        for db in (self.reader, self.operator, self.worker):
            self.denied(
                db,
                "UPDATE xcontrol.central_postbox_items SET text=? WHERE post_id=?",
                ("forged", post_id),
            )
            self.denied(
                db, "DELETE FROM xcontrol.central_postbox_items WHERE post_id=?", (post_id,)
            )
        for db in (self.reader, self.operator):
            self.denied(
                db,
                "UPDATE xcontrol.central_postbox_items SET status='rejected' WHERE post_id=?",
                (post_id,),
            )
        self.denied(
            self.worker,
            "UPDATE xcontrol.central_postbox_items SET status='accepted',accepted_json=?,core_post_id=? WHERE post_id=?",
            (encoded({"owner": OWNER}), str(uuid.uuid4()), post_id),
        )
        self.assertEqual(self.store.detail(post_id)["status"], "pending")
        self.admin.conn.execute(self.install, prepare=False)
        self.assertEqual(self.store.detail(post_id)["status"], "pending")

    def test_native_auto_accept_and_older_core_schema_upgrade_preserve_core_rls(self):
        before = self.admin.one(
            "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid='xautoposter.posts'::regclass"
        )
        self.admin.execute("ALTER TABLE xautoposter.posts DROP COLUMN review_mode CASCADE")
        self.admin.execute("ALTER TABLE xautoposter.posts ALTER COLUMN quality_score SET NOT NULL")
        self.admin.execute("ALTER TABLE xautoposter.posts ALTER COLUMN value_score SET NOT NULL")
        self.admin.conn.execute(self.install, prepare=False)
        self.assertEqual(
            self.admin.one(
                "SELECT relrowsecurity,relforcerowsecurity FROM pg_class WHERE oid='xautoposter.posts'::regclass"
            ),
            before,
        )
        self.cfg["postbox"]["auto_accept"] = True
        self.owner.set_config(
            value=self.cfg,
            expected_version=2,
            actor=OWNER,
            operation_id=str(uuid.uuid4()),
            now=self.now,
        )
        self.control.apply_config(version=3, now=self.now)
        post_id = self.import_one()
        row = self.store.detail(post_id)
        self.assertEqual(row["status"], "accepted")
        post = self.worker.one(
            "SELECT * FROM xautoposter.posts WHERE id=?",
            (self.store._row(post_id)["core_post_id"],),
        )
        self.assertEqual(
            json.loads(post["evidence_json"])["github_postbox"]["owner"], "system:postbox:3"
        )
        self.assertIsNone(post["quality_score"])
        self.assertIsNone(post["value_score"])
        self.assertIsNone(
            approval_reason(
                SimpleNamespace(
                    db=self.worker,
                    publisher=SimpleNamespace(
                        _x_account_id=TARGET["account_id"], channel="channel"
                    ),
                ),
                post,
                self.now,
            )
        )


if __name__ == "__main__":
    unittest.main()
