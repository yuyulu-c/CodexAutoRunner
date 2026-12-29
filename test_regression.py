"""Offline regressions. No desktop interaction or access to production credentials."""
import base64
import concurrent.futures
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import urllib.parse
import zipfile

from PIL import Image, ImageDraw

import codex_account_manager as am
import codex_core as core
import codex_multi_instance as mi
import github_updater as upd
import relayshift_bridge as bridge

loader = importlib.machinery.SourceFileLoader("client", str(Path(__file__).with_name("codex_client.pyw")))
client = importlib.util.module_from_spec(importlib.util.spec_from_loader("client", loader))
loader.exec_module(client)


def fake_auth(i, exp=None):
    claims = {"email": f"user{i}@example.invalid"}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return {"tokens": {"account_id": str(i), "access_token": f"test.{payload}.dummy", "refresh_token": "dummy"}}


def add_fake(args):
    root, i = args
    return bool(am.NativeAccountManager(root / "store.json", root / "default", root / "instances").upsert_auth_payload(fake_auth(i)))


class Sandbox(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "default"
        self.instances = self.root / "instances"
        self.mgr = self.new_manager()

    def new_manager(self):
        return am.NativeAccountManager(self.root / "store.json", self.home, self.instances)


class AccountTests(Sandbox):
    def test_replace_transient_and_persistent_sharing_violation(self):
        dest = self.root/"store.json"
        dest.write_text("{}")
        real_replace = os.replace
        with patch.object(am.time,"sleep"),patch.object(am.os,"replace") as replace:
            def retry(src,target):
                if replace.call_count < 3:
                    raise PermissionError()
                real_replace(src,target)
            replace.side_effect = retry
            am._atomic_write_json(dest,{"version":1})
            self.assertEqual(replace.call_count,3)
            replace.side_effect = PermissionError()
            with self.assertRaises(PermissionError):
                am._atomic_write_json(dest,{"version":2})
        self.assertEqual(json.loads(dest.read_text()),{"version":1})
        self.assertFalse(list(self.root.glob("*.tmp.*")))

    def test_parallel_writers(self):
        for executor, start in [(concurrent.futures.ThreadPoolExecutor, 0),
                                (concurrent.futures.ProcessPoolExecutor, 20)]:
            with executor(max_workers=4) as ex:
                self.assertTrue(all(ex.map(add_fake, [(self.root, i) for i in range(start, start + 20)])))
        self.assertEqual(len(self.mgr._load_store()["accounts"]), 40)

    def test_malformed_store_not_overwritten(self):
        self.mgr.store_path.write_text("{")
        with self.assertRaises(RuntimeError):
            self.mgr.upsert_auth_payload(fake_auth(1))
        self.assertEqual(self.mgr.store_path.read_text(), "{")

    def test_refresh_coalesced_and_synced(self):
        a = self.mgr.upsert_auth_payload(fake_auth(1))
        b = self.mgr.upsert_auth_payload(fake_auth(2))
        iso = self.instances / "one" / "codex_home"
        other = self.instances / "two" / "codex_home"
        for h in [self.home, iso]:
            self.mgr.write_auth_json(a.account_id, h)
        self.mgr.write_auth_json(b.account_id, other)
        old = (other / "auth.json").read_bytes()
        ready = threading.Event()

        def refresh(*args, **kwargs):
            ready.set()
            time.sleep(.25)
            return 200, fake_auth(1, int(time.time()) + 3600)["tokens"], ""

        with patch.object(am, "_http_json_request", side_effect=refresh) as http:
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                first = ex.submit(self.mgr.refresh_access_token, a.account_id)
                self.assertTrue(ready.wait(3))
                second = ex.submit(self.new_manager().refresh_access_token, a.account_id)
                self.assertTrue(first.result() and second.result())
            self.assertEqual(http.call_count, 1)
        self.assertTrue(old == (other / "auth.json").read_bytes())
        for h in [self.home, iso]:
            self.assertTrue(json.loads((h / "auth.json").read_bytes())["tokens"] == self.mgr.get_account_record(a.account_id)["tokens"])
        self.mgr.upsert_auth_payload(fake_auth(1), automatic=True)
        self.assertTrue(am.extract_identity_from_tokens(self.mgr.get_account_record(a.account_id)["tokens"])["access_exp"] > time.time())

    def test_stale_default_binding_not_used(self):
        a = self.mgr.upsert_auth_payload(fake_auth(1))
        self.mgr.write_auth_json(a.account_id)
        (self.home / "auth.json").write_text("{}")
        self.assertIsNone(self.mgr.get_bound_account_id())

    def test_migration_and_shared_email(self):
        a = self.mgr.upsert_auth_payload(fake_auth(1))
        item = core.QueueItem(target_account_id="legacy", target_account_email=a.email)
        self.assertEqual(self.mgr.map_legacy_ids(["legacy", a.account_id], [item]), [a.account_id])
        auth = fake_auth(1)
        auth["tokens"]["account_id"] = "alt"
        b = self.mgr.upsert_auth_payload(auth)
        self.assertNotEqual(a.account_id, b.account_id)
        self.assertEqual(core.filter_candidate_accounts_for_item(item, [a, b], None), [])
        self.assertEqual(self.mgr.map_legacy_ids(["legacy"], [item]), ["legacy"])

    def test_expiry_and_network_errors(self):
        for expiry in (0, int(time.time()), "bad"):
            a = self.mgr.upsert_auth_payload(fake_auth(1, expiry))
            with patch.object(am, "_http_json_request", return_value=(400, {}, "invalid_grant")) as http:
                result = self.mgr.refresh_single_quota(a.account_id)
                self.assertEqual(http.call_count, 1)
                self.assertFalse(result.has_usable_quota)
                self.assertTrue(result.is_subscription_invalid)
        a = self.mgr.upsert_auth_payload(fake_auth(1))
        with patch.object(am, "_http_json_request", return_value=(200, {"rate_limit":{"primary_window":{"used_percent": 10}}}, "")):
            self.assertTrue(self.mgr.refresh_single_quota(a.account_id).has_usable_quota)
        for response in [(200, {}, ""), (403, {}, ""), OSError()]:
            with patch.object(am, "_http_json_request", side_effect=[response]):
                result = self.mgr.refresh_single_quota(a.account_id)
                self.assertFalse(result.has_usable_quota or result.is_subscription_invalid)

    def test_refresh_boundary(self):
        with patch.object(am.time, "time", return_value=10000):
            for exp in [10120, 10121]:
                a = self.mgr.upsert_auth_payload(fake_auth(1, exp))
                with patch.object(self.mgr, "refresh_access_token", return_value=False) as refresh, \
                        patch.object(am, "_http_json_request", return_value=(200, {}, "")):
                    self.mgr.refresh_single_quota(a.account_id)
                    self.assertEqual(refresh.call_count, int(exp == 10120))

    def test_browser_cleanup(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            port = busy.getsockname()[1]
            busy.listen()
            with patch.object(am, "OAUTH_LISTEN_PORT", port), patch.object(am.webbrowser, "open") as launch:
                with self.assertRaisesRegex(RuntimeError, "监听"):
                    self.mgr.login_via_oauth()
                launch.assert_not_called()
        with patch.object(am, "OAUTH_LISTEN_PORT", port), patch.object(am.webbrowser, "open", side_effect=[False, OSError(), True]):
            for reason in ("浏览器", "浏览器", "超时"):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.mgr.login_via_oauth(timeout_sec=0.15)
            event = threading.Event()
            event.set()
            with self.assertRaisesRegex(RuntimeError, "取消"):
                self.mgr.login_via_oauth(cancel_event=event)

    def test_bad_state_ignored_and_error_body_never_echoed(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        def browser(url):
            state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
            for query in ["state=wrong&error=ignored", "code=dummy&state=" + state]:
                with socket.create_connection(("127.0.0.1", port), timeout=2) as s:
                    s.sendall(f"GET /auth/callback?{query} HTTP/1.0\r\n\r\n".encode())
            return True

        with patch.object(am, "OAUTH_LISTEN_PORT", port), patch.object(am.webbrowser, "open", browser), \
                patch.object(am, "_http_json_request", return_value=(400, {}, "untrusted body")):
            with self.assertRaisesRegex(RuntimeError, "HTTP 400") as err:
                self.mgr.login_via_oauth(timeout_sec=3)
            self.assertNotIn("untrusted", str(err.exception))

    def test_redaction(self):
        self.assertNotIn("dummy", am.redact_secrets('{"access_token":"dummy", "id_token": "dummy"} Bearer dummy refresh_token=dummy'))


class InstanceTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.multi = mi.CodexMultiInstanceManager(self.home, max_parallel_instances=1)
        self.multi.instances_root = self.instances
        self.handle = self.multi.get_isolated_instance("test")

    def test_profile_boundaries(self):
        ud = str(self.handle.electron_user_data)
        def proc(pid, ppid, *args, born=0):
            return Mock(info=dict(pid=pid, ppid=ppid, name="ChatGPT.exe", cmdline=["app", *args], create_time=born))
        procs = [proc(1, 0), proc(2, 1, "--user-data-dir=" + ud, born=100), proc(3, 2),
                 proc(4, 3), proc(5, 4), proc(6, 1, "--user-data-dir=" + ud + "2"),
                 proc(7, 1000, "--type=renderer"), proc(8, 1, "--user-data-dir", ud),
                 proc(9, 1, "--type=renderer"), proc(10, 2, "--type=renderer", born=10)]
        with patch.object(mi.psutil, "process_iter", return_value=procs):
            self.assertEqual(self.multi.find_running_instance_pids(self.handle), {2, 3, 4, 5, 8})
            self.assertEqual(self.multi.find_running_instance_pids(self.multi.get_default_instance()), {1, 9})
            self.assertTrue(self.multi.has_capacity(self.handle, self.multi.running_profiles()))
            with self.assertRaisesRegex(RuntimeError, "上限"):
                self.multi.launch_instance(self.multi.get_isolated_instance("new"), Mock())

    def test_seed_merge_preserves_private_state(self):
        self.home.mkdir()
        gs = ".codex-global-state.json"
        dst = self.handle.codex_home / gs
        dst.parent.mkdir(parents=True)
        dst.write_text(json.dumps({"local-projects":{"a":{"name":"local"}}, "project-order":["a"],"other":1}))
        (self.home / gs).write_text(json.dumps({"local-projects":{"a":{}, "b":{}}, "project-order":["b","a"], "other":2}))
        for _ in range(2):
            self.multi.seed_instance_codex_home(self.handle, Mock())
        self.assertEqual(json.loads(dst.read_text()), {"local-projects":{"a":{"name":"local"}, "b":{}}, "project-order":["a","b"],"other":1})
        state = {"local-projects":[{"id":"a"}]}
        mi.merge_project_state(state, {"local-projects":[{"id":"a"},{"project_id":"b"}]})
        self.assertEqual(len(state["local-projects"]), 2)
        dst.write_text("{")
        with self.assertRaises(ValueError):
            self.multi.seed_instance_codex_home(self.handle, Mock())
        self.assertEqual(dst.read_text(), "{")

    def test_cold_window_waits_for_focus_and_render(self):
        runner = core.CodexAutomationRunner()
        mgr = Mock()
        mgr.find_running_instance_pids.return_value = {10}
        mgr.launch_instance.return_value = self.handle
        mgr.get_default_instance.return_value = self.handle
        win = Mock()
        with patch.object(core, "find_codex_window", return_value=(win,"","")) as find, \
                patch.object(core, "focus_window", side_effect=[False, True, True]), \
                patch.object(core, "scan_codex_ui", side_effect=[Mock(input_control=None, visual=None, ocr_input_point=None),Mock()]), \
                patch.object(runner, "_sleep"), patch.object(runner, "_restore_project_navigation", return_value=False):
            self.assertIs(runner._ensure_codex_open("", "", "", instance_handle=self.handle, multi_mgr=mgr, account_mgr=Mock())[0], win)
            self.assertEqual(find.call_count, 3)
            self.assertEqual(find.call_args.kwargs["allowed_pids"], {10})

    def test_close_refuses_busy(self):
        with patch.object(mi, "get_codex_work_status", return_value=bridge.CodexWorkStatus(True)), patch.object(mi.psutil, "Process") as proc:
            with self.assertRaises(RuntimeError):
                self.multi.close_instance(self.handle)
            proc.assert_not_called()

    def test_existing_default_never_relaunched_on_focus_or_render_failure(self):
        runner = core.CodexAutomationRunner()
        win = Mock()
        with patch.object(self.multi, "find_running_instance_pids", side_effect=[{10},set(),{10},{10},{10}]), \
                patch.object(core, "find_codex_window", side_effect=[RuntimeError(),(win,"",""),(win,"",""),(win,"","")]), \
                patch.object(core, "focus_window", side_effect=[False, True, True]), \
                patch.object(core, "scan_codex_ui", side_effect=[Mock(input_control=None,visual=None,ocr_input_point=None),
                                                                  Mock()]), \
                patch.object(runner, "_sleep"),patch.object(runner, "_launch_codex_app") as launch, \
                patch.object(runner, "_restore_project_navigation",return_value=False):
            self.assertIs(runner._ensure_codex_open("","","",multi_mgr=self.multi)[0],win)
            launch.assert_not_called()

    def test_cold_default_launch_once_and_recheck_after_discovery(self):
        runner = core.CodexAutomationRunner()
        win = Mock()
        with patch.object(core,"discover_codex_launch_targets",return_value=[("appid","test")]), \
                patch.object(core,"find_codex_window",return_value=(win,"","")),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"scan_codex_ui",return_value=Mock()),patch.object(runner,"_sleep"), \
                patch.object(runner,"_start_default_target",return_value=True) as launch, \
                patch.object(self.multi,"find_running_instance_pids") as pids:
            pids.side_effect = [set(),set(),{10},{10}]
            self.assertIs(runner._ensure_codex_open("","","",multi_mgr=self.multi)[0],win)
            launch.assert_not_called()
            pids.side_effect = [set(),set(),set(),set(),{10}]
            self.assertIs(runner._ensure_codex_open("","","",multi_mgr=self.multi)[0],win)
            launch.assert_called_once()

    def test_no_pid_does_not_override_active_work(self):
        runner = core.CodexAutomationRunner()
        with patch.object(core,"discover_codex_launch_targets",return_value=[("appid","test")]), \
                patch.object(self.multi,"find_running_instance_pids",return_value=set()), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(True)), \
                patch.object(runner,"_start_default_target") as launch:
            with self.assertRaisesRegex(RuntimeError,"不重复启动"):
                runner._launch_codex_app("","",self.multi)
            launch.assert_not_called()

    def test_two_default_roots_refuse_close_or_launch(self):
        procs = [Mock(info=dict(pid=pid,ppid=parent,name="ChatGPT.exe",cmdline=["app"]))
                 for pid,parent in [(1,101),(2,202)]]
        with patch.object(mi.psutil,"process_iter",return_value=procs),patch.object(mi.psutil,"Process") as proc, \
                patch.object(mi,"desktop_windows",return_value={101:1,201:2}), \
                patch.object(mi,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core.CodexAutomationRunner,"_launch_codex_app") as launch:
            with self.assertRaisesRegex(RuntimeError,"多个默认"):
                self.multi.close_instance(self.multi.get_default_instance())
            with self.assertRaisesRegex(RuntimeError,"多个默认"):
                core.CodexAutomationRunner()._ensure_codex_open("","","",multi_mgr=self.multi)
            proc.assert_not_called()
            launch.assert_not_called()

    def test_multiple_roots_one_visible_only_reuse_never_close(self):
        procs = [Mock(info=dict(pid=pid,ppid=100,name="ChatGPT.exe",cmdline=["app"])) for pid in (1,2)]
        handle = self.multi.get_default_instance()
        with patch.object(mi.psutil,"process_iter",return_value=procs), \
                patch.object(mi,"desktop_windows",return_value={120:2}) as windows:
            self.assertEqual(self.multi.find_running_instance_pids(handle,for_window=True),{2})
            with self.assertRaises(mi.InstanceWindowError):
                self.multi.find_running_instance_pids(handle)
            windows.return_value = {}
            with self.assertRaises(mi.InstanceWindowError):
                self.multi.find_running_instance_pids(handle,for_window=True)

    def test_detached_renderer_is_not_a_running_window(self):
        orphan = Mock(info=dict(pid=25,ppid=100,name="ChatGPT.exe",
                                cmdline=["app","--type=renderer","--user-data-dir="+str(self.handle.electron_user_data)]))
        with patch.object(mi.psutil,"process_iter",return_value=[orphan]):
            self.assertFalse(self.multi.find_running_instance_pids(self.handle))

    def test_missing_input_never_restarts_user_window(self):
        for count in range(1,7):
            for busy in (True,False):
                restart,delay=core.compute_locate_retry_plan(count,busy)
                self.assertFalse(restart)
                self.assertLessEqual(delay,60)

    def test_launch_discovery_uses_only_store_app(self):
        output = "OpenAI.Codex_abc!Skydive\nOther!App\nOpenAI.Codex_abc!App\n"
        with patch.object(core.subprocess,"run",return_value=Mock(returncode=0,stdout=output)):
            self.assertEqual(core.discover_codex_launch_targets(),[("appid","OpenAI.Codex_abc!App")])

    def test_launch_discovery_shortcut_no_glob_error(self):
        folder = self.root / "Microsoft/Windows/Start Menu/Programs/nested"
        folder.mkdir(parents=True)
        for name in ("Codex.lnk","CodexAutoRunner.lnk","ChatGPT.lnk"):
            (folder/name).touch()
        with patch.dict(os.environ,{"APPDATA":str(self.root),"ProgramData":"","LOCALAPPDATA":"","ProgramFiles":""}), \
                patch.object(core.subprocess,"run",side_effect=OSError):
            self.assertEqual(core.discover_codex_launch_targets(),[("shortcut",str(folder/"Codex.lnk"))])

    def test_restore_existing_hidden_no_second_launch(self):
        runner = core.CodexAutomationRunner(log_cb=lambda *a: None)
        with patch.object(core,"desktop_windows",side_effect=[{},{100:10},{100:10}]), \
                patch.object(self.multi,"find_running_instance_pids",return_value={10}), \
                patch.object(core.ctypes.windll.user32,"ShowWindowAsync") as show, \
                patch.object(runner,"_start_default_target") as launch:
            self.assertTrue(runner._recover_background_window(self.multi,self.multi.get_default_instance(),{10}))
            show.assert_called_once_with(100,core.SW_RESTORE)
            launch.assert_not_called()

    def test_background_reactivation_only_same_idle_store_once(self):
        runner = core.CodexAutomationRunner()
        handle = self.multi.get_default_instance()
        target = ("appid","OpenAI.Codex_abc!App")
        with patch.object(core,"desktop_windows",return_value={}) as windows, \
                patch.object(self.multi,"background_store_root",return_value=None) as store, \
                patch.object(self.multi,"find_running_instance_pids",return_value={10}), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(True)) as status, \
                patch.object(core,"discover_codex_launch_targets",return_value=[target]), \
                patch.object(runner,"_start_default_target",return_value=True) as launch:
            self.assertFalse(runner._recover_background_window(self.multi,handle,{10}))
            store.return_value=10
            self.assertFalse(runner._recover_background_window(self.multi,handle,{10}))
            status.return_value=bridge.CodexWorkStatus(False)
            windows.side_effect=[{},{},{11:10}]
            self.assertFalse(runner._recover_background_window(self.multi,handle,{10}))
            windows.side_effect=None
            self.assertTrue(runner._recover_background_window(self.multi,handle,{10}))
            self.assertFalse(runner._recover_background_window(self.multi,handle,{10}))
            launch.assert_called_once_with([target])

    def test_window_ready_with_sidebar_before_input(self):
        runner = core.CodexAutomationRunner()
        win = Mock()
        state = Mock(input_control=None,visual=None,ocr_input_point=None,conversation_locked=False)
        with patch.object(self.multi,"find_running_instance_pids",return_value={10}), \
                patch.object(core,"find_codex_window",return_value=(win,"","")),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"scan_codex_ui",return_value=state),patch.object(runner,"_sleep"), \
                patch.object(runner,"_restore_project_navigation",return_value=False), \
                patch.object(runner,"_sidebar_ready",return_value=True),patch.object(runner,"_launch_codex_app") as launch:
            self.assertIs(runner._ensure_codex_open("","","",multi_mgr=self.multi)[0],win)
            launch.assert_not_called()

    def test_binding_changes_before_isolated_launch(self):
        account = Mock()
        account.get_bound_account_id.return_value = self.handle.account_id
        with patch.object(self.multi,"seed_instance_codex_home") as seed,patch.object(mi.subprocess,"Popen") as popen:
            with self.assertRaisesRegex(RuntimeError,"已绑定默认"):
                self.multi.launch_instance(self.handle,account)
            seed.assert_not_called()
            popen.assert_not_called()

    def test_slow_alias_launch_does_not_submit_second_launch(self):
        exe = self.root / "dummy.exe"
        exe.touch()
        with patch.object(self.multi,"find_running_instance_pids",return_value=set()), \
                patch.object(self.multi,"running_profiles",return_value=set()),patch.object(self.multi,"seed_instance_codex_home"), \
                patch.object(self.multi,"_launch_via_desktop_package") as fallback,patch.object(mi.subprocess,"Popen") as alias, \
                patch.object(mi.time,"monotonic",side_effect=[0,30]):
            with self.assertRaisesRegex(RuntimeError,"超时"):
                self.multi._launch_locked(self.handle,Mock(),str(exe),"",18,None)
            alias.assert_called_once()
            fallback.assert_not_called()

    def test_same_default_manual_switch_is_noop(self):
        account = Mock()
        account.get_bound_account_id.return_value = "test"
        runner = core.CodexAutomationRunner()
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status") as work,patch.object(runner,"_restart_codex_desktop") as restart:
            self.assertFalse(runner.switch_default_account(account,self.multi,"test","native",""))
            work.assert_not_called()
            restart.assert_not_called()
            account.write_auth_json.assert_not_called()

    def test_manual_switch_busy_then_idle_and_confirmed(self):
        account, manager = Mock(), Mock()
        account.get_bound_account_id.return_value = "old"
        manager.find_running_instance_pids.return_value = {100}
        runner = core.CodexAutomationRunner()
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(True)) as work, \
                patch.object(runner,"_restart_codex_desktop") as restart,patch.object(runner,"_ensure_codex_open") as ensure:
            with self.assertRaises(RuntimeError):
                runner.switch_default_account(account,manager,"target","native","")
            manager.bind_default_for_switch.assert_not_called()
            restart.assert_not_called()
            account.get_bound_account_id.side_effect = ["old","target","target"]
            work.return_value = bridge.CodexWorkStatus(False)
            self.assertTrue(runner.switch_default_account(account,manager,"target","native",""))
            manager.bind_default_for_switch.assert_called_once_with(account,"target","old")
            restart.assert_called_once()
            ensure.assert_called_once()

    def test_account_double_click_targets_pressed_row_and_rejects_stale_row(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        app.tree_accounts = Mock()
        app.tree_accounts.identify_row.return_value = "acc_1"
        app.tree_accounts.identify_region.return_value = "cell"
        app._row_account_map = {"acc_1":("a","account")}
        app._switch_default_account_async = Mock()
        event = Mock(x=50,y=40)
        app._on_account_drag_start(event)
        app._on_account_drag_end(event)
        self.assertEqual(app._on_account_double_click(event),"break")
        app._switch_default_account_async.assert_called_once_with("a","account")
        app._on_account_drag_start(event)
        app._row_account_map["acc_1"] = ("b","new")
        app._on_account_double_click(event)
        app.tree_accounts.identify_row.return_value = ""
        app._on_account_double_click(event)
        app._switch_default_account_async.assert_called_once()

    def test_center_on_current_monitor_and_expand_small_window(self):
        work = core._WIN_RECT(-1920,0,0,1040)
        self.assertEqual(core._centered_window(core._WIN_RECT(-500,90,600,890),work),(-1510,120,1100,800))
        self.assertIsNone(core._centered_window(core._WIN_RECT(-1510,120,-410,920),work))
        self.assertEqual(core._centered_window(core._WIN_RECT(0,0,600,400),work),(-1490,180,1060,680))
        self.assertEqual(core._centered_window(core._WIN_RECT(0,0,2200,1500),work),(-1912,8,1904,1024))

    def test_switch_revalidates_isolate_and_state_under_launch_lock(self):
        account = Mock()
        account.get_bound_account_id.return_value = "a"
        with patch.object(self.multi,"find_running_instance_pids") as pids, \
                patch.object(mi,"get_codex_work_status") as status:
            pids.side_effect = [{10},{20}]
            with self.assertRaisesRegex(RuntimeError,"已有多开"):
                self.multi.bind_default_for_switch(account,"b","a")
            pids.side_effect = None
            pids.return_value = set()
            status.return_value = bridge.CodexWorkStatus(True,last_event="state_unavailable")
            with self.assertRaisesRegex(RuntimeError,"读取失败"):
                self.multi.bind_default_for_switch(account,"b","a")
            self.assertFalse(self.multi.bind_default_for_switch(account,"a","a"))
            with self.assertRaisesRegex(RuntimeError,"绑定已变化"):
                self.multi.bind_default_for_switch(account,"b","c")
            account.write_auth_json.assert_not_called()
            status.return_value = bridge.CodexWorkStatus(False)
            self.assertTrue(self.multi.bind_default_for_switch(account,"b","a"))
            account.write_auth_json.assert_called_once_with("b",target_codex_home=self.home)


class WorkSignalTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.folder = self.home / time.strftime("sessions/%Y/%m/%d")
        self.folder.mkdir(parents=True)
        self.path = self.folder / "rollout-test.jsonl"

    def write(self,*events):
        self.path.write_text("\n".join(json.dumps(e if isinstance(e,dict) else
                               {"type":"event_msg","payload":{"type":e}}) for e in events), encoding="utf8")

    def status(self):
        return bridge.get_codex_work_status(codex_dir=self.home)

    def index(self,source="guardian_review",archived=0,name="guardian review"):
        db = sqlite3.connect(self.home / "state_5.sqlite")
        db.executescript("""
            CREATE TABLE projects(id,name);
            CREATE TABLE threads(id,project_id,name,title,cwd,rollout_path,updated_at_ms,archived,thread_source);
        """)
        db.execute("INSERT INTO threads VALUES ('t',NULL,?,'','dir',?,0,?,?)",
                   (name,str(self.path),archived,source))
        db.commit()
        db.close()

    def test_screenshot_110159_internal_review_does_not_return_as_pending(self):
        self.index()
        self.write({"type":"session_meta"},{"type":"compaction"},{"type":"thread_settings_applied"})
        self.assertFalse(self.status().is_working)
        self.write("task_started")
        self.assertFalse(self.status().is_working)

    def test_archived_entry_not_resurrected_by_directory_scan(self):
        self.index("user",1,"old")
        self.write("task_started")
        self.assertFalse(self.status().is_working)

    def test_unindexed_review_and_real_subagent(self):
        meta = {"type":"session_meta","payload":{"thread_source":"guardian_review","id":"test"}}
        self.write(meta,"task_started")
        self.assertFalse(self.status().is_working)
        meta["payload"]["thread_source"] = "subagent"
        self.write(meta,"task_started","thread_settings_applied")
        self.assertTrue(self.status().is_working)
        self.assertIn("未关联项目",self.status().describe())
        self.assertNotIn("当前会话",self.status().describe())

    def test_real_user_named_like_review_stays_protected(self):
        self.index("user")
        self.write("task_started","user_message",{"type":"thread_settings_applied"})
        self.assertTrue(self.status().is_working)
        self.assertEqual(self.status().last_event,"task_started")

    def test_settings_do_not_create_or_revive_work(self):
        settings = {"type":"thread_settings_applied"}
        self.write({"type":"session_meta"},{"type":"compaction"},settings)
        self.assertFalse(self.status().is_working)
        self.write("task_started","task_complete",settings)
        self.assertFalse(self.status().is_working)
        stale = {"type":"event_msg","timestamp":"2020-01-01T00:00:00Z","payload":{"type":"task_started"}}
        self.write(stale,settings)
        self.assertFalse(self.status().is_working)
        self.write(stale,{"type":"response_item","payload":{"type":"function_call"}},settings)
        self.assertTrue(self.status().is_working)
        self.write("task_complete","user_message",settings)
        self.assertTrue(self.status().is_working)

    def test_unreadable_or_truncated_is_not_idle_or_claimed_busy(self):
        self.path.write_text('{"type":')
        state = self.status()
        self.assertTrue(state.is_working)
        self.assertEqual(state.label,"待核实")
        self.assertIn("不完整",state.describe())
        (self.home / "state_5.sqlite").write_bytes(b"not sqlite")
        self.assertIn("读取失败",self.status().describe())

    def test_busy_badge_rechecks_without_account_refresh(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        app.lbl_work_badge = Mock()
        app.events = Mock()
        app._set_work_badge(True, True)
        self.assertEqual(app.lbl_work_badge.configure.call_args.kwargs["text"],"待核实")
        self.assertGreater(app._work_badge_check,time.monotonic())
        with patch.object(client.threading,"Thread",side_effect=lambda target,daemon: Mock(start=target)), \
                patch.object(client,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)):
            app._recheck_work_badge()
        app.events.put.assert_called_once_with(("work_badge",(False,False)))
        app._set_work_badge(False)
        self.assertFalse(app._work_badge_check)


class SchedulingTests(Sandbox):
    def setUp(self):
        super().setUp()
        self.a = bridge.CodexAccountInfo("a","a","a","",hourly_pct=85,weekly_pct=75,quota_status="ok")
        self.runner = core.CodexAutomationRunner(log_cb=lambda *args: None)

    def plan(self, items, **kwargs):
        return core.select_dispatchable_queue_candidate(items,[self.a],"a",[],lambda p,t: bridge.CodexWorkStatus(p=="busy"),**kwargs)

    def test_skip_busy_then_cooling(self):
        q = [core.QueueItem(project=p) for p in ("busy","cool","next")]
        self.assertEqual(self.plan(q, cooldown_remaining=lambda key,w: 10 if key=="cool" else 0)["index"],2)
        self.assertFalse(self.plan(q, multi_account_parallel=False)["ready"])

    def test_route_never_dispatches_continuation_to_empty_isolate(self):
        def mode(busy, default, iso, slot=True, same=False):
            return core.route_for_history("isolated", same_account=same, default_busy=busy,
                                          default_history=default, isolated_history=iso, capacity=slot)
        self.assertIn("等待默认实例", mode(True,True,False)[1])
        self.assertEqual(mode(False,True,False)[0],"switch_default")
        self.assertEqual(mode(True,True,False,same=True)[0],"default")
        self.assertIn("主会话",mode(False,False,False)[1])
        self.assertEqual(mode(True,False,True)[0],"isolated")
        self.assertIn("上限",mode(True,False,True,False)[1])

    def test_same_account_never_falls_back_to_an_isolate(self):
        for busy in (True,False):
            for history in (True,False):
                mode,reason = core.route_for_history("isolated",same_account=True,default_busy=busy,
                                                     default_history=history,isolated_history=True,
                                                     isolated_running=True,capacity=True)
                self.assertEqual(mode,"default" if history else "")
        self.assertIn("不为同一账号",reason)
        mode,reason = core.route_for_history("isolated",same_account=False,default_busy=False,
                                             default_history=True,isolated_history=False,
                                             isolated_running=True,capacity=True)
        self.assertEqual(mode,"")
        self.assertIn("先关闭",reason)

    def test_locked_elsewhere_no_click_or_submission(self):
        self.assertTrue(bridge.conversation_locked("已在另一个 应用中 打开"))
        self.assertTrue(bridge.conversation_locked("Already open in another app"))
        self.assertFalse(bridge.conversation_locked("Create branch"))
        self.runner._dispatch_guard = lambda: True
        with patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core,"focus_window",return_value=True),patch.object(self.runner,"_verify_destination",return_value=True), \
                patch.object(core,"scan_codex_ui",return_value=Mock(conversation_locked=True)), \
                patch.object(core,"pyautogui") as ui,patch.object(self.runner,"_focus_input_box") as focus:
            result = self.runner._send_instruction_once(Mock(),"a",False,core.RunConfig(target_project="A"),Mock(),"step",False)
            self.assertEqual(result.status,"target_mismatch")
            focus.assert_not_called()
            self.assertFalse(ui.mock_calls)

    def test_route_eligibility_preserves_pin_fifo_and_barrier(self):
        b = bridge.CodexAccountInfo("b","b","b","",hourly_pct=95,weekly_pct=95,quota_status="ok")
        def plan(q):
            return core.select_dispatchable_queue_candidate(
                q,[b,self.a],"a",["b"],lambda p,t: bridge.CodexWorkStatus(False),
                instance_route=lambda item,acc: ("default","") if acc == self.a else ("","没有主会话"))
        pinned = core.QueueItem(project="A",target_account_id="b")
        auto = core.QueueItem(project="A")
        other = core.QueueItem(project="B")
        self.assertEqual(plan([auto])["account"],self.a)
        blocked = plan([pinned,auto,core.QueueItem(kind="wait"),other])
        self.assertFalse(blocked["ready"])
        self.assertIn("没有主会话",blocked["blockers"][0])
        self.assertEqual(plan([pinned,auto,other])["index"],2)

    def test_empty_home_does_not_create_or_click(self):
        empty = bridge.LocalCodexProject("p","A",0)
        with patch.object(core,"load_codex_local_projects",return_value=[empty]), \
                patch.object(self.runner,"_locate_project_in_sidebar") as locate, \
                patch.object(self.runner,"_create_new_chat_in_project") as create:
            self.assertFalse(self.runner._select_project_in_codex(Mock(),"A",codex_home=self.home))
            locate.assert_not_called()
            create.assert_not_called()
        empty.threads = [bridge.LocalCodexThread("1","Title"),bridge.LocalCodexThread("2","Title longer")]
        self.assertIsNone(core.continuation_thread([empty],"A","Tit"))
        self.assertEqual(core.continuation_thread([empty],"A","Title").thread_id,"1")

    def test_busy_default_and_empty_isolate_hold_pinned_job(self):
        item = core.QueueItem(text="x",project="A",thread="Title",target_account_id="a")
        cfg = core.RunConfig(prompt_queue=[item],use_relayshift=True,multi_account_parallel=True,account_backend="native")
        main = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("1","Title")])
        empty = bridge.LocalCodexProject("p","A",0)
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core,"NativeAccountManager") as am, \
                patch.object(core,"CodexMultiInstanceManager") as mm,patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",side_effect=lambda *a,**kw: bridge.CodexWorkStatus(kw["scope"]=="any")), \
                patch.object(core,"load_codex_local_projects",side_effect=lambda h:[main if h == self.home else empty]), \
                patch.object(self.runner,"_ensure_codex_open") as launch,patch.object(self.runner,"_restart_codex_desktop") as restart, \
                patch.object(self.runner,"_wait_until",side_effect=core.TaskStoppedError) as wait, \
                patch.object(core,"pyautogui") as ui,patch.object(core,"KeepAwake"):
            am.return_value.map_legacy_ids.return_value = []
            am.return_value.list_accounts.return_value = ([self.a],"b")
            am.return_value.default_codex_home = self.home
            mm.return_value.get_isolated_instance.return_value.codex_home = self.instances
            mm.return_value.profile_running.return_value = False
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            self.assertIn("等待默认实例",wait.call_args.kwargs["phase"])
            empty.threads = [bridge.LocalCodexThread("2","Title")]
            wait.reset_mock()
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            self.assertIn("等待默认实例",wait.call_args.kwargs["phase"])
            launch.assert_not_called()
            restart.assert_not_called()
            am.return_value.write_auth_json.assert_not_called()
            self.assertFalse(ui.mock_calls)
            self.assertEqual(self.runner._peek_head_item(),item)

    def test_other_project_same_bound_account_reuses_default_only(self):
        item = core.QueueItem(text="x",project="B",new_chat=True,target_account_id="a")
        cfg = core.RunConfig(prompt_queue=[item],use_relayshift=True,multi_account_parallel=True,account_backend="native")
        handle = mi.CodexInstanceHandle("a","a",self.home,self.home,True)
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core,"NativeAccountManager") as am, \
                patch.object(core,"CodexMultiInstanceManager") as mm,patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",side_effect=lambda *a,**kw: bridge.CodexWorkStatus(kw["scope"]=="any",project_name="A")), \
                patch.object(self.runner,"_ensure_codex_open",side_effect=core.TaskStoppedError) as launch, \
                patch.object(self.runner,"_restart_codex_desktop") as restart,patch.object(self.runner,"_wait_for_unlock",return_value=True), \
                patch.object(self.runner,"_wait_until",side_effect=AssertionError("should not wait")), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"KeepAwake"):
            am.return_value.map_legacy_ids.return_value = []
            am.return_value.list_accounts.return_value = ([self.a],"a")
            am.return_value.get_bound_account_id.return_value = "a"
            mm.return_value.get_default_instance.return_value = handle
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            self.assertIs(launch.call_args.kwargs["instance_handle"],handle)
            mm.return_value.get_isolated_instance.assert_not_called()
            mm.return_value.bind_default_for_switch.assert_not_called()
            mm.return_value.launch_instance.assert_not_called()
            restart.assert_not_called()
            am.return_value.write_auth_json.assert_not_called()
            self.assertFalse(ui.mock_calls)

    def test_repeat_persistence_finite_and_infinite(self):
        a = core.QueueItem(text="hello", project="A", repeat_count=3, target_account_id="a")
        b = core.QueueItem(text="later", project="B", repeat_count=0)
        self.runner.set_prompt_queue([a,b,core.QueueItem(kind="wait",delay_sec=10)])
        for n in (3,2,1):
            head = self.runner._peek_head_item()
            self.assertEqual(head.repeat_count, n)
            _, rest = self.runner._pop_item_matching(head)
            self.runner.set_prompt_queue(json.loads(json.dumps(rest)))
        for _ in range(5):
            self.assertEqual(self.runner._peek_head_item(), b)
            _, rest = self.runner._pop_item_matching(b)
            self.assertEqual(len(rest),2)
            self.assertEqual(rest[0]["repeat_count"],0)
        self.assertEqual(self.runner._snapshot_queue_items()[1].kind,"wait")

    def test_loop_held_in_fifo_slot_and_invalid_counts(self):
        for val in [None, -1, 1.5, "x", False, 100000]:
            item = core.normalize_queue_item({"text":"a","repeat_count":val})
            self.assertEqual(item.repeat_count,1)
        items = [core.QueueItem(text="a",project="A",repeat_count=0),core.QueueItem(text="b",project="A"),
                 core.QueueItem(text="c",project="B",repeat_count=2),core.QueueItem(kind="wait")]
        self.runner.set_prompt_queue(items)
        plan = self.plan(items,cooldown_remaining=lambda k,w: 100 if k=="a" else 0)
        self.assertEqual(plan["index"],2)
        self.runner._pop_item_matching(plan["item"],plan["index"])
        self.assertEqual([t.repeat_count for t in self.runner._snapshot_queue_items()],[0,1,1,1])

    def test_receipt_wins_over_stale_ui_and_new_once(self):
        item = core.QueueItem(text="a", project="A", repeat_count=2, new_chat=True)
        self.runner.set_prompt_queue([item])
        revision, stale = self.runner.queue_with_revision()
        self.runner._pop_item_matching(item, continue_after_first=True)
        self.assertFalse(self.runner.set_prompt_queue(stale, expected_revision=revision))
        self.assertEqual(self.runner._peek_head_item().repeat_count, 1)
        self.assertFalse(self.runner._peek_head_item().new_chat)

    def test_valid_confirmed_send_loop_job(self):
        cfg = core.RunConfig(prompt_queue=[core.QueueItem(text="x",project="A",repeat_count=0),
                                          core.QueueItem(text="y",project="B")], use_relayshift=False,max_cycles=2)
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core,"NativeAccountManager") as am_cls, \
                patch.object(core,"CodexMultiInstanceManager") as mm_cls, patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(self.runner,"_ensure_codex_open",return_value=(Mock(ProcessId=123),"","")), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_wait_for_unlock",return_value=True), \
                patch.object(self.runner,"_select_project_in_codex",return_value=True), \
                patch.object(self.runner,"_send_instruction_once",return_value=core.SendOutcome("confirmed","")) as send, \
                patch.object(self.runner,"_wait_until",side_effect=AssertionError("unexpected wait")), \
                patch.object(core,"pyautogui"),patch.object(core,"KeepAwake"):
            mm_cls.return_value.find_running_instance_pids.return_value = {123}
            mm_cls.return_value.get_default_instance.return_value = mi.CodexInstanceHandle("", "", self.home, self.home, True)
            am_cls.return_value.map_legacy_ids.return_value = []
            self.assertEqual(self.runner.run(cfg),0)
            self.assertEqual([c.kwargs["prompt_text"] for c in send.call_args_list],["x","y"])
            self.assertEqual(self.runner.get_prompt_queue(), [cfg.prompt_queue[0].to_dict()])
            send.reset_mock()
            runner = core.CodexAutomationRunner(log_cb=lambda *a: None)
            with patch.object(runner,"_ensure_codex_open",return_value=(Mock(ProcessId=123),"","")), \
                    patch.object(runner,"_foreground",return_value=True),patch.object(runner,"_sleep"), \
                    patch.object(runner,"_wait_for_unlock",return_value=True), \
                    patch.object(runner,"_select_project_in_codex",return_value=True), \
                    patch.object(runner,"_send_instruction_once",send):
                self.assertEqual(runner.run(cfg,head_once=True),0)
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["prompt_text"],"x")
                self.assertEqual(runner.get_prompt_queue(),[i.to_dict() for i in cfg.prompt_queue])
                cfg.prompt_queue.insert(0,core.QueueItem(kind="wait",delay_sec=5))
                with self.assertRaisesRegex(RuntimeError,"延时屏障"):
                    runner.run(cfg,head_once=True)
                send.assert_called_once()

    def test_queue_ui_repeat_callback(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        row = core.QueueItem(text="a",project="A").to_dict()
        app._prompt_queue = [row]
        app._sync_queue_change = Mock()
        app._set_queue_repeat(row,0)
        self.assertEqual(row["repeat_count"],0)
        app._set_queue_repeat(dict(row), 6)
        self.assertEqual(row["repeat_count"],0)
        app._sync_queue_change.assert_called_once_with(select_idx=0)

    def test_title_unique_prefix_and_missing_characters(self):
        name = "123456789abcXXX123456789abc123456789abc"
        self.assertTrue(bridge.matches_unique_title(name[:12],name,[name]))
        self.assertFalse(bridge.matches_unique_title(name[:12],name,[name,name+"!"]))
        self.assertFalse(bridge.matches_unique_title(name[:12],name,[name,name[:12]+"extra"]))
        self.assertTrue(bridge.matches_unique_title(name.replace("XXX",""),name,[name]))
        self.assertFalse(bridge.matches_unique_title(name.replace("XXX","ZZ"),name,[name]))
        self.assertFalse(bridge.matches_unique_title("123",name,[name]))

    @staticmethod
    def _title_frame(background=24, ink=255, literal=False, height=900):
        shot = Image.new("RGB", (1600, height), (background,)*3)
        draw = ImageDraw.Draw(shot)
        draw.rectangle((0,0,388,height-1),fill=(background-5,)*3)
        draw.rectangle((0,0,1599,51),fill=(background-5,)*3)
        draw.rectangle((410,16,467,36),fill=(ink,)*3)  # Menu, not title.
        for x in range(420,580,20):
            draw.rectangle((x,79,x+14,95),outline=(ink,)*3,width=2)
        if literal:
            draw.line([(587,82),(592,96),(598,82)],fill=(ink,)*3,width=2)
        p = 615 if literal else 589
        draw.line([(p,85),(p+5,90),(p+9,85)],fill=(ink,)*3,width=1)
        draw.rectangle((1300,79,1320,95),fill=(ink,)*3)
        draw.rectangle((420,119,624,138),fill=(ink,)*3)
        return shot

    def test_header_dropdown_not_a_literal_v(self):
        title = "检查窗口标题区域"
        for background, ink in [(24,255),(245,0)]:
            for literal in (True, False):
                shot = self._title_frame(background,ink,literal)
                box = bridge.header_box(shot)
                self.assertEqual(box[0],420)
                self.assertLessEqual(abs(box[2] - (599 if literal else 575)),1)
                def ocr(canvas):
                    # Only the title should reach OCR, independent of how it reads an arrow.
                    self.assertGreater(canvas.height,120)
                    self.assertEqual(canvas.height % 120,0)
                    self.assertEqual(canvas.getpixel((0,0)),(255,255,255))
                    text = title + ("v" if literal else "")
                    return [bridge.OcrLine(40,40,canvas.width-40,80,text,text)]
                with patch.object(bridge,"run_windows_ocr",side_effect=ocr):
                    result = bridge.read_header(shot)
                self.assertEqual(bridge.matches_unique_title(result,title,[title]),not literal)
                self.assertEqual(bridge.matches_unique_title(result,title+"v",[title+"v"]),literal)
                self.assertFalse(bridge.matches_unique_title(result,title,[title,title+"v"]))

    def test_header_does_not_depend_on_window_height_or_accept_body(self):
        for height in (680,1357,2100):
            shot = self._title_frame(height=height)
            self.assertEqual(bridge.header_box(shot), (420,63,575,110))
            shot.paste((24,)*3,(390,53,1600,111))
            with patch.object(bridge,"run_windows_ocr") as ocr:
                self.assertEqual(bridge.read_header(shot),"")
                ocr.assert_not_called()
        shot = self._title_frame()
        shot.paste((24,)*3,(390,0,1600,54))
        self.assertEqual(bridge.header_box(shot,144),(420,63,575,110))
        self.assertIsNone(bridge.header_box(Image.new("L",(1000,800)),144))

    def test_header_ocr_requires_complete_single_row(self):
        shot = self._title_frame()
        shot.paste((24,)*3,(582,72,615,99))  # No dropdown, far-right actions still visible.
        self.assertEqual(bridge.header_box(shot),(420,63,575,110))
        part = bridge.OcrLine(40,40,210,80,"","检查窗口")
        end = bridge.OcrLine(211,42,405,82,"","标题区域")
        with patch.object(bridge,"run_windows_ocr",return_value=[end,part]):
            self.assertEqual(bridge.read_header(shot),"检查窗口 标题区域")
        for lines in ([part],[end],[part,bridge.OcrLine(211,84,405,110,"","标题区域")]):
            with patch.object(bridge,"run_windows_ocr",return_value=lines):
                self.assertEqual(bridge.read_header(shot),"")

    def test_title_ocr_batch_recovers_merged_letters_without_fuzzy_substitution(self):
        target = "制作《Line Studio》GPT版动画"
        wrong = target.replace("Line","山e")
        shot = self._title_frame()
        def recognize(canvas):
            # The first, enlarged row is wrong. Two smaller views agree.
            lines = []
            for i, label in enumerate([wrong, target, target]):
                band = canvas.crop((0,120*i,canvas.width,120*(i+1)))
                x = core.np.flatnonzero((core.np.asarray(band.convert("L")) < 120).any(axis=0))
                lines.append(bridge.OcrLine(int(x[0]),120*i+52,int(x[-1])+1,120*i+68,label,label))
            return lines
        cache = {}
        with patch.object(bridge,"run_windows_ocr",side_effect=recognize) as ocr:
            for _ in range(4):
                self.assertEqual(bridge.read_header(shot,known_titles=[target],cache=cache),target)
            self.assertEqual(ocr.call_count,1)
            self.assertEqual(bridge.read_header(shot,known_titles=[target,wrong],cache=cache),"")
            self.assertEqual(ocr.call_count,1)
            shot.putpixel((425,86),(255,255,255))
            bridge.read_header(shot,known_titles=[target],cache=cache)
            self.assertEqual(ocr.call_count,2)
        self.assertEqual(bridge._resolve_header([wrong]*6,[target]),wrong)
        self.assertFalse(bridge.matches_unique_title(wrong,target,[target]))
        self.assertEqual(bridge._resolve_header([wrong,target],[target]),"")
        self.assertEqual(bridge._resolve_header([target]*8+[wrong],[target,wrong]),"")

    def test_title_spacing_retry_only_for_unresolved_input(self):
        shot = self._title_frame()
        target = "分析 HTTP 和 JavaScript 日志"
        misread = "分析 HTTP 和 JavaScHpt 日志"
        poor = {0:[misread,misread,"分析HTIP和JavaScript日志"]}
        with patch.object(bridge,"_read_ocr_tiles",side_effect=[poor,{0:[target,target]}]) as reader:
            result = bridge.read_header(shot,known_titles=[target])
            self.assertEqual(result,target)
            self.assertEqual(reader.call_count,2)
        for known, expected in [([target,misread],""),([misread],misread)]:
            with patch.object(bridge,"_read_ocr_tiles",return_value={0:[misread,misread,target]}) as reader:
                self.assertEqual(bridge.read_header(shot,known_titles=known),expected)
                reader.assert_called_once()

    def test_zoomed_separator_wins_over_unrelated_dpi(self):
        shot = self._title_frame()
        shot.paste((58,)*3,(389,52,1600,53))
        for dpi in (96,120,144,192):
            self.assertEqual(bridge.header_box(shot,dpi),(420,63,575,110))

    def test_header_fragments_parent_and_active_document_must_agree(self):
        wr = (0,0,1600,900)
        win = Mock(NativeWindowHandle=7)
        tid = "12345678-1234-1234-1234-123456789abc"
        box = bridge.header_box(self._title_frame())
        doc = Mock(ControlTypeName="DocumentControl",NativeWindowHandle=0,IsOffscreen=False)
        doc.GetParentControl.return_value = win
        doc.GetPropertyValue.return_value = "app://-/local/"+tid
        button = Mock(ControlTypeName="ButtonControl",Name="混合 ABC 标题",NativeWindowHandle=0,IsOffscreen=False)
        button.GetParentControl.return_value = doc
        label = Mock(ControlTypeName="TextControl",Name="混合",NativeWindowHandle=0,IsOffscreen=False)
        label.GetParentControl.return_value = button
        def bounds(ctrl):
            return (420,76,460,98) if ctrl is label else (409,67,612,107)
        with patch.object(core.auto,"ControlFromPoint",return_value=label),patch.object(core,"get_rect_tuple",side_effect=bounds):
            self.assertEqual(self.runner._header_control(win,wr,box,tid),button.Name)
            self.assertIsNone(self.runner._header_control(win,wr,box,"other"))
            doc.GetPropertyValue.return_value = "https://example.invalid/?next=app://-/local/"+tid
            self.assertEqual(self.runner._document_thread_id(doc),"")
            doc.GetPropertyValue.return_value = "app://-/index.html#/local/"+tid
            self.assertEqual(self.runner._document_thread_id(doc),tid)
            doc.GetParentControl.return_value = None
            self.assertEqual(self.runner._header_control(win,wr,box,tid),"")

    def test_second_title_hit_does_not_search_the_page(self):
        win = Mock(NativeWindowHandle=7)
        wr = (0,0,1600,900)
        box = bridge.header_box(self._title_frame())
        button = Mock(ControlTypeName="ButtonControl",Name="Visible",NativeWindowHandle=0,IsOffscreen=False)
        button.GetParentControl.return_value = win
        with patch.object(core.auto,"ControlFromPoint",side_effect=[None,button]) as probe, \
                patch.object(core,"get_rect_tuple",return_value=(410,67,610,107)):
            self.assertEqual(self.runner._header_control(win,wr,box),"Visible")
            self.assertEqual([p.args for p in probe.call_args_list],[(435,86),(497,86)])

    def test_bound_document_conflict_blocks_ocr_and_input(self):
        self.runner._dispatch_guard = lambda: True
        self.runner._selected_title, self.runner._thread_id = "Target","id"
        shot = self._title_frame()
        with patch.object(core,"focus_window",return_value=True),patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,*shot.size)), \
                patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(self.runner,"_header_control",return_value=None), \
                patch.object(core,"read_header",return_value="Target") as ocr, \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"paste_text_into_focused_input") as paste:
            result = self.runner._send_instruction_once(Mock(NativeWindowHandle=0),"test",False,
                core.RunConfig(target_project="A"),Mock(),"step",False)
            self.assertEqual(result.status,"target_mismatch")
            self.assertIn("ID",result.detail)
            ocr.assert_not_called()
            paste.assert_not_called()
            self.assertFalse(ui.mock_calls)

    def test_dark_large_sidebar_has_multiscale_folder_and_thread_checks(self):
        shot = self._title_frame()
        shot.paste((224,)*3,(58,301,182,320))
        shot.paste((224,)*3,(58,348,259,367))
        scale = 78/52
        first = [bridge.OcrLine(round(x*scale),round(y*scale),round(220*scale),round((y+18)*scale),s,s)
                 for x,y,s in [(24,301,"d emo"),(58,348,"错误识别")]]
        with patch.object(bridge,"run_windows_ocr",return_value=first), \
                patch.object(bridge,"_read_ocr_tiles",return_value={0:["demo"],1:["混排ABC"]}) as read:
            _,rows = bridge.parse_codex_sidebar_and_header(shot,0,0,["demo"],True,known_thread_titles=["混排ABC"])
            self.assertEqual([(p.name,[t.title for t in p.threads]) for p in rows],[("demo",["混排ABC"])])
            self.assertEqual({t.height for i,t in read.call_args.args[0] if i==1},{19,20,22,40})

    def test_similarity_is_local_to_navigation_not_queue_identity(self):
        desired, seen = "课程项目mod", "课程项目m 。 d"
        self.assertNotEqual(bridge.project_key(seen), bridge.project_key(desired))
        score = bridge.project_ocr_similarity(seen, desired, [desired, "unrelated"])
        self.assertAlmostEqual(score, 6/7)
        for near in (desired, "课程项目mod2", "课程项目mop", "课程项目", "课程项目m 。 d"):
            self.assertFalse(bridge.project_ocr_similarity(seen, desired, [desired, near]))
        for bad, name in (("testl","test1"),("test","tesl"),("工程模块1","工程模块2"),
                          ("工程完整名","工程另外名"),("foo 1234","foo 123")):
            self.assertFalse(bridge.project_ocr_similarity(bad, name, [name]))

    def test_similar_folder_requires_unique_full_child_no_visible_conflict(self):
        name, title = "课程项目mod", "完整的项目会话名称不能只核对开头"
        child = bridge.SidebarThread(title, (40,210,190,230), (90,220))
        folder = bridge.SidebarProject("课程项目m 。 d", (10,180,160,200), (80,190), [child])
        def match(rows=None, requested=title, extra=(), controls=()):
            return core._similar_project_row(rows or [folder],name,[name,"Other"],requested,
                                             [title,*extra],controls,100)
        self.assertIs(match()[0], folder)
        self.assertIsNone(match(requested=""))
        self.assertIsNone(match(extra=[title]))
        self.assertIsNone(match([folder,folder]))
        self.assertIsNone(match(controls=[bridge.OcrLine(10,80,160,100,"Other","Other")]))
        self.assertIsNotNone(match(controls=[bridge.OcrLine(10,180,160,200,"Other","Other")]))
        self.assertIsNone(match([folder,bridge.SidebarProject(name,(10,50,160,80),(60,65),[])]))
        child.title = title[:12]
        self.assertIsNone(match())
        child.title = title
        folder.name = "Other"
        self.assertIsNone(match())

    def test_fuzzy_navigation_no_scroll_and_wrong_final_heading_still_blocks(self):
        name, title = "课程项目mod", "继续这个项目"
        db = [bridge.LocalCodexProject("p",name,0,threads=[bridge.LocalCodexThread("t",title)])]
        frame = self._title_frame()
        child = bridge.SidebarThread(title,(35,630,159,654),(99,642))
        row = bridge.SidebarProject("课程项目m 。 d",(15,600,118,621),(76,611),[child])
        def parse(*a,**kw):
            kw["diagnostics"].update(divider=260,width=260,known=False)
            return "",[row]
        self.runner._dispatch_guard = lambda: True
        with patch.object(core,"load_codex_local_projects",return_value=db), \
                patch.object(core,"_window_rect",return_value=(0,0,*frame.size)), \
                patch.object(core,"focus_window",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"locate_composer_visually",return_value=(None,frame)), \
                patch.object(core,"parse_codex_sidebar_and_header",side_effect=parse), \
                patch.object(core.ImageGrab,"grab",side_effect=lambda bbox,**k: frame.crop(bbox)), \
                patch.object(self.runner,"_sidebar_controls",return_value=[]), \
                patch.object(self.runner,"_header_control",side_effect=["另一个项目",title]), \
                patch.object(core,"pyautogui") as ui:
            win = Mock(NativeWindowHandle=0)
            self.assertFalse(self.runner._select_project_in_codex(win,name,title,expected_id="t"))
            self.assertIn("标题控件",self.runner._target_issue)
            self.assertTrue(self.runner._select_project_in_codex(win,name,title,expected_id="t"))
            self.assertEqual(ui.click.call_count,2)
            ui.click.assert_called_with(99,642)
            ui.scroll.assert_not_called()
            ui.press.assert_not_called()
            ui.hotkey.assert_not_called()

    def test_small_dark_header_preserves_original_polarity(self):
        shot = Image.new("RGB",(500,300),(25,)*3)
        shot.paste((223,)*3,(180,40,260,51))
        def read(tiles,**kw):
            dark = [tile for _,tile in tiles if tile.height==38 and tile.width>340]
            self.assertTrue(dark)
            self.assertTrue(kw["single_line"])
            return {0:["易错标题","完整标题","完整标题"]}
        with patch.object(bridge,"_read_ocr_tiles",side_effect=read):
            self.assertEqual(bridge.read_header(shot,(180,32,260,60),known_titles=["完整标题"]),"完整标题")

    def test_uniquely_clipped_panel_title_survives_bad_resized_ellipsis(self):
        frame = self._title_frame()
        full = "制作英文标题 StudioTools 演示"
        prefix = "制作英文标题 StudioTools"
        scale = 78/52
        line = bridge.OcrLine(87,round(325*scale),381,round(343*scale),prefix+"..",prefix+"..")
        with patch.object(bridge,"run_windows_ocr",return_value=[line]), \
                patch.object(bridge,"_read_ocr_tiles",return_value={0:[prefix+"一"]}):
            rows = bridge._compact_sidebar_lines(frame,389,52,[],[full])
            self.assertEqual(rows[0].clean_text,prefix+"..")
            self.assertTrue(bridge.matches_unique_title(rows[0].clean_text,full,[full]))
            self.assertFalse(bridge.matches_unique_title(rows[0].clean_text,full,[full,prefix+"副本"]))

    def test_physical_dpi_context_restores_on_error(self):
        setter = Mock(side_effect=[None, 234, 123])
        with patch.object(core.ctypes.windll.user32,"SetThreadDpiAwarenessContext",setter):
            with self.assertRaisesRegex(ValueError,"probe"):
                with core._physical_desktop():
                    raise ValueError("probe")
        self.assertEqual([c.args[0].value for c in setter.call_args_list],
                         [core.ctypes.c_void_p(v).value for v in (-4,-3,234)])

    def test_physical_frame_not_virtualized_uia_bounds(self):
        win = Mock(NativeWindowHandle=123)
        def get_frame(hwnd,kind,ptr,size):
            self.assertEqual((hwnd.value,kind),(123,9))
            r = ptr._obj
            r.left,r.top,r.right,r.bottom = -1580,60,-213,989
            return 0
        with patch.object(core,"get_rect_tuple",return_value=(0,0,2050,1394)), \
                patch.object(core.ctypes.windll.dwmapi,"DwmGetWindowAttribute",side_effect=get_frame) as dwm:
            self.assertEqual(core._window_rect(win),(-1580,60,-213,989))
            dwm.side_effect = None
            dwm.return_value = 1
            self.assertEqual(core._window_rect(win),(0,0,2050,1394))

    def test_composer_failure_preserves_frame_for_navigation(self):
        frame = self._title_frame()
        with patch.object(core.ImageGrab,"grab",return_value=frame), \
                patch.object(core,"locate_composer_visually_from_rgb",side_effect=ValueError):
            self.assertEqual(core.locate_composer_visually((0,0,*frame.size)),(None,frame))

    def test_empty_editor_and_unknown_folder_do_not_block_readable_frame(self):
        frame = self._title_frame()
        def parse(*args,**kw):
            kw["diagnostics"].update(width=389,divider=389,chatgpt=False)
            return "",[]
        with patch.object(core,"_window_rect",return_value=(0,0,*frame.size)), \
                patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"locate_composer_visually",return_value=(None,frame)), \
                patch.object(core,"parse_codex_sidebar_and_header",side_effect=parse), \
                patch.object(self.runner,"_sidebar_controls",return_value=[]), \
                patch.object(core,"load_codex_local_projects",return_value=[bridge.LocalCodexProject("p","A",0)]):
            self.assertTrue(self.runner._sidebar_ready(Mock(),self.home))
            with patch.object(core,"header_box",return_value=None):
                self.assertFalse(self.runner._sidebar_ready(Mock(),self.home))

    def test_header_hit_test_checks_visibility_button_geometry_and_window(self):
        win = Mock(NativeWindowHandle=7)
        box = bridge.header_box(self._title_frame())
        wr = (-1700,100,-100,1000)
        button = Mock(ControlTypeName="ButtonControl",Name="Title",IsOffscreen=False,NativeWindowHandle=0)
        button.GetParentControl.return_value = win
        label = Mock(ControlTypeName="TextControl",Name="Title",IsOffscreen=False,NativeWindowHandle=0)
        label.GetParentControl.return_value = button
        with patch.object(core.auto,"ControlFromPoint",return_value=label) as hit, \
                patch.object(core,"get_rect_tuple",return_value=(-1290,167,-1090,207)) as rect:
            self.assertEqual(self.runner._header_control(win,wr,box),"Title")
            hit.assert_called_once_with(-1265,186)
            label.GetParentControl.return_value = win
            self.assertEqual(self.runner._header_control(win,wr,box),"Title")
            label.GetParentControl.return_value = button
            label.IsOffscreen = True
            self.assertEqual(self.runner._header_control(win,wr,box),"")
            label.IsOffscreen = False
            button.GetParentControl.return_value = Mock(NativeWindowHandle=8,GetParentControl=Mock(return_value=None))
            self.assertEqual(self.runner._header_control(win,wr,box),"")
            button.GetParentControl.return_value = win
            for other in [(-1670,167,-1520,207),(-1290,310,-1090,360)]:
                rect.return_value = other
                self.assertEqual(self.runner._header_control(win,wr,box),"")

    def test_title_control_overrides_ocr_not_a_different_conversation(self):
        title = "检查窗口标题区域"
        self.runner._selected_title, self.runner._thread_id = title, "t"
        self.runner._selected_home = self.home
        local = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("t",title)])
        shot = self._title_frame()
        win = Mock(NativeWindowHandle=0)
        with patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,1600,900)), \
                patch.object(core,"load_codex_local_projects",return_value=[local]), \
                patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(core.ImageGrab,"grab",side_effect=lambda bbox,**kw:shot.crop(bbox)) as capture, \
                patch.object(self.runner,"_header_control",return_value=title) as control, \
                patch.object(core,"read_header",return_value=title+"丷") as ocr:
            self.assertTrue(self.runner._verify_destination(win,"A"))
            ocr.assert_not_called()
            control.return_value = title[:-1]+"甲"
            ocr.return_value = title
            self.assertFalse(self.runner._verify_destination(win,"A"))
            self.assertIn("标题控件",self.runner._target_issue)
            self.assertNotIn(title[:-1],self.runner._target_issue)
            ocr.assert_not_called()
            control.return_value = ""
            self.assertTrue(self.runner._verify_destination(win,"A"))
            for wrong in (title[:-1],title+"丷",title[:-1]+"乙",""):
                ocr.return_value = wrong
                self.assertFalse(self.runner._verify_destination(win,"A"))
            ocr.return_value = title
            capture.side_effect = lambda bbox,**kw:Image.new("RGB",shot.crop(bbox).size)
            self.assertFalse(self.runner._verify_destination(win,"A"))
            self.assertIn("变化",self.runner._target_issue)
            local.threads.append(bridge.LocalCodexThread("dup",title+"副本"))
            self.assertFalse(self.runner._verify_destination(win,"A"))
            self.assertIn("不唯一",self.runner._target_issue)

    def test_title_rechecked_before_paste_and_before_submit(self):
        title = "检查窗口标题区域"
        self.runner._selected_title, self.runner._thread_id = title, "t"
        self.runner._selected_home = self.home
        self.runner._dispatch_guard = lambda: True
        local = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("t",title)])
        shot = self._title_frame()
        state = core.CodexUIState((0,0,1600,900),0,None,None,None,None,None,None,None,None,None,None,False)
        state.input_rect = (400,710,1300,810)
        win = Mock(NativeWindowHandle=0)
        for checks, pasted, sent in [([title,"Other"],0,0),([title,title,"Other"],1,0),([title]*3,1,1)]:
            with patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                    patch.object(core,"get_rect_tuple",return_value=state.window_rect), \
                    patch.object(core,"load_codex_local_projects",return_value=[local]), \
                    patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                    patch.object(core.ImageGrab,"grab",side_effect=lambda bbox,**kw:shot.crop(bbox)), \
                    patch.object(self.runner,"_header_control",side_effect=checks), \
                    patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                    patch.object(core,"focus_window",return_value=True),patch.object(core,"scan_codex_ui",return_value=state), \
                    patch.object(core,"read_input_text_via_clipboard",side_effect=["","test"]), \
                    patch.object(core,"paste_text_into_focused_input") as paste,patch.object(core,"pyautogui") as ui, \
                    patch.object(self.runner,"_wait_rollout_started",return_value=True):
                result = self.runner._send_instruction_once(win,"test",False,core.RunConfig(target_project="A"),
                                                            Mock(),"step",False)
                self.assertEqual(result.status,"confirmed" if sent else "target_mismatch")
                self.assertEqual(paste.call_count,pasted)
                self.assertEqual(ui.press.call_count,sent)

    def test_divider_not_code_block_or_body(self):
        shot = Image.new("L",(2000,1349),24)
        shot.paste(28,(0,0,389,1349))
        shot.paste(38,(389,55,390,1349))
        shot.paste(42,(666,350,1800,1090))
        self.assertEqual(bridge.detect_sidebar_right_x(shot),390)
        body = bridge.OcrLine(260,108,450,124,"Title","Title")
        with patch.object(bridge,"run_windows_ocr",return_value=[body]):
            self.assertEqual(bridge.read_header(shot),"")

    def test_late_header_recovers_without_second_click(self):
        shot = self._title_frame()
        win = Mock(NativeWindowHandle=0)
        local = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("t","Title")])
        row = bridge.SidebarProject("A",(0,0,1,1),(0,0),[bridge.SidebarThread("Title",(0,0,1,1),(100,500))])
        self.runner._dispatch_guard = lambda: True
        with patch.object(core,"pyautogui") as ui, patch.object(core,"focus_window",return_value=True) as focus, \
                patch.object(self.runner,"_foreground",return_value=True), patch.object(self.runner,"_sleep"), \
                patch.object(core,"load_codex_local_projects",return_value=[local]), \
                patch.object(self.runner,"_locate_project_in_sidebar",return_value=(row,local,"",[])) as locate, \
                patch.object(core,"get_rect_tuple",return_value=(0,0,1600,900)), \
                patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(self.runner,"_header_control",return_value=""), \
                patch.object(core.ImageGrab,"grab",side_effect=lambda bbox,**kw:shot.crop(bbox)), \
                patch.object(core,"read_header",side_effect=["Wrong","Title","Title"]):
            self.assertEqual(self.runner._prepare_destination(win,"A","Title",self.home,False,lambda:"","t"),"")
            locate.assert_called_once()
            focus.assert_called_once()
            ui.click.assert_called_once_with(100,500)
            local.threads[0].thread_id = "replaced"
            self.assertFalse(self.runner._verify_destination(win,"A"))
            self.assertIn("ID",self.runner._target_issue)

    def test_preflight_never_recovers_by_changing_target_or_recreating_chat(self):
        self.runner._dispatch_guard = lambda: True
        with patch.object(self.runner,"_foreground",return_value=True), patch.object(self.runner,"_sleep"), \
                patch.object(core,"focus_window",return_value=True) as focus, \
                patch.object(self.runner,"_create_new_chat_in_project",return_value=False) as create, \
                patch.object(self.runner,"_verify_destination",return_value=True) as verify, \
                patch.object(self.runner,"_select_project_in_codex",return_value=False) as select:
            for reason in ("账号不一致","队列已变化","窗口进程不匹配"):
                issues = Mock(side_effect=["","",reason])
                self.assertEqual(self.runner._prepare_destination(Mock(),"A","",self.home,False,issues),reason)
            self.assertEqual(select.call_count,3)
            focus.assert_not_called()
            self.assertEqual(self.runner._prepare_destination(Mock(),"A","",self.home,True,lambda:""),"")
            create.assert_called_once()
            verify.assert_called_once()

    def test_new_chat_recheck_rejects_duplicate_projects_despite_heading(self):
        locals_ = [bridge.LocalCodexProject(k,"A",0) for k in ("p","q")]
        with patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,1600,900)), \
                patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"locate_composer_visually",return_value=(None,Mock())), \
                patch.object(core,"verify_new_chat_project_via_ocr",return_value=(True,"")) as heading, \
                patch.object(core,"load_codex_local_projects",return_value=locals_) as load, \
                patch.object(core,"pyautogui") as ui:
            self.runner._dispatch_guard = lambda: True
            reason = self.runner._prepare_destination(Mock(),"A","",self.home,True,lambda:"")
            self.assertIn("不唯一",reason)
            load.assert_called_with(self.home)
            heading.assert_not_called()
            self.assertFalse(ui.mock_calls)

    def test_missing_composer_rescan_once_and_no_resend_on_uncertainty(self):
        self.runner._dispatch_guard = lambda: True
        empty = core.CodexUIState((0,0,1600,900),0,None,None,None,None,None,None,None,None,None,None,False)
        ready = core.replace(empty,input_rect=(400,710,1300,810))
        with patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core,"focus_window",return_value=True), patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(self.runner,"_verify_destination",return_value=True), \
                patch.object(core,"scan_codex_ui",side_effect=[empty,ready]) as scan, \
                patch.object(core,"get_rect_tuple",return_value=empty.window_rect), \
                patch.object(core,"read_input_text_via_clipboard",side_effect=["","test"]), \
                patch.object(core,"paste_text_into_focused_input") as paste, \
                patch.object(self.runner,"_wait_rollout_started",return_value=False), \
                patch.object(core,"pyautogui") as ui:
            result = self.runner._send_instruction_once(Mock(),"test",False,core.RunConfig(target_project="A"),
                                                        Mock(),"step",False)
            self.assertEqual(result.status,"uncertain")
            self.assertEqual(scan.call_count,2)
            ui.click.assert_called_once()
            paste.assert_called_once()
            ui.press.assert_called_once_with("enter")

    def test_compact_header_measured_before_dpi_guess(self):
        shot = Image.new("L",(1280,764),255)
        shot.paste(249,(0,0,180,764))
        shot.paste(249,(0,0,1280,26))
        shot.paste(241,(180,26,1280,27))
        shot.paste(50,(196,40,290,51))
        shot.paste(100,(298,44,299,45))
        shot.paste(100,(299,45,301,46))
        shot.paste(100,(301,44,302,45))
        for dpi in (0,96,120,144):
            self.assertEqual(bridge.header_box(shot,dpi),(196,31,290,55))

    def test_compact_sidebar_two_pass_names_and_missing_tile(self):
        shot = Image.new("L",(1280,764),255)
        shot.paste(249,(0,0,180,764))
        shot.paste(249,(0,0,1280,26))
        first = []
        for x,y,label in [(12,390,"项目"),(31,416,"test 1"),(31,439,"错字"),
                          (14,469,"0 test"),(33,491,"另一行")]:
            shot.paste(60,(30,y-5,66,y+5))
            first.append(bridge.OcrLine(3*x,3*(y-5),220,3*(y+5),label,label))
        def second(label,idx):
            return bridge.OcrLine(40,40+120*idx,184,80+120*idx,label,label)
        # The third tile was omitted: the fourth must stay under the second folder.
        tiles = [second("testl",0),second("完整标题",1),second("另一个标题",3)]
        def parse(names):
            with patch.object(bridge,"run_windows_ocr",side_effect=[first,tiles]) as ocr:
                _, rows = bridge.parse_codex_sidebar_and_header(shot,100,50,names,sidebar_only=True)
                self.assertEqual(ocr.call_args_list[0].args[0].size,(540,2292))
                return rows
        rows = parse(["test","test1"])
        self.assertEqual([(p.name,p.center[1]) for p in rows],[("test1",466),("test",519)])
        self.assertEqual([(p.threads[0].title,p.threads[0].center[1]) for p in rows],
                         [("完整标题",489),("另一个标题",541)])
        for competing in ("testl","test 1"):
            self.assertNotIn("test1",[row.name for row in parse(["test","test1",competing])])

    @staticmethod
    def _light_sidebar():
        shot = Image.new("RGB",(2560,1530),"white")
        shot.paste((249,)*3,(0,0,360,1530))
        shot.paste((249,)*3,(0,0,2560,53))
        return shot

    def test_light_sidebar_recovers_omitted_row_and_rejects_competing_readings(self):
        shot = self._light_sidebar()
        scale = 78/53
        first = []
        for x,y,label in [(24,778,"项目"),(25,828,""),(60,876,"错字"),(25,935,"test"),(60,982,"其他")]:
            if x == 25:
                shot.paste((52,)*3,(25,y-9,46,y+9))
            shot.paste((52,)*3,(60,y-9,118,y+9))
            if label:
                first.append(bridge.OcrLine(round(x*scale),round((y-9)*scale),round(118*scale),
                                            round((y+9)*scale),label,label))
        def parse(names):
            with patch.object(bridge,"run_windows_ocr",return_value=first) as ocr, \
                    patch.object(bridge,"_read_ocr_tiles",return_value={
                        1:["testl","test 1"],2:["错字","完整标题"],3:["test"],4:["其他"]}) as tiles:
                info = {}
                _, rows = bridge.parse_codex_sidebar_and_header(
                    shot,0,0,names,True,diagnostics=info,known_thread_titles=["完整标题","其他"])
                self.assertTrue(info["light"])
                self.assertGreater(ocr.call_args.args[0].height,shot.height)
                self.assertEqual({im.height for idx,im in tiles.call_args.args[0] if idx == 1},{40,24,20,16})
                return [(p.name,p.center[1],[t.title for t in p.threads]) for p in rows]
        self.assertEqual(parse(["test1","test"]),[("test1",828,["完整标题"]),("test",935,["其他"])])
        self.assertNotIn("test1",[p[0] for p in parse(["test1","test","testl"])])

    def test_sidebar_variant_batches_keep_original_row_indices(self):
        tiles = [(i,Image.new("L",(80,40))) for i in range(30)]
        tiles.extend((i,Image.new("L",(80,20))) for i in range(30))
        primary = [bridge.OcrLine(40,40,120,80,"testl","testl")]
        alternatives = [bridge.OcrLine(40,20,120,40,"test 1","test 1"),
                        bridge.OcrLine(40,140,120,160,"test","test")]
        with patch.object(bridge,"run_windows_ocr",side_effect=[primary,alternatives]) as ocr:
            self.assertEqual(bridge._read_ocr_tiles(tiles),{0:["testl","test 1"],2:["test"]})
            self.assertEqual([call.args[0].height for call in ocr.call_args_list],[3600,1800])

    def test_muted_section_recovery_requires_agreement(self):
        shot = self._light_sidebar()
        for y in (460,778):
            shot.paste((144,)*3,(24,y-10,68,y+10))
        for heading,expected in [("置顶置顶置顶",True),("置顶顶顶",False)]:
            with patch.object(bridge,"run_windows_ocr",return_value=[]), \
                    patch.object(bridge,"_read_ocr_tiles",return_value={
                        -1:[heading],-2:["项目项目项目"]}) as tiles:
                info = {}
                bridge.parse_codex_sidebar_and_header(shot,0,0,["test"],True,diagnostics=info)
                self.assertEqual(info["full_pinned"],expected)
                self.assertTrue(info["section"])
                self.assertEqual([(i,t.size) for i,t in tiles.call_args.args[0]],[(-1,(140,20)),(-2,(140,20))])
        child = bridge.OcrLine(60,580,130,600,"最近","最近")
        self.assertIsNone(bridge._recent_boundary(shot,[child],360,53))

    def test_recent_explicit_or_faint_heading_never_part_of_project(self):
        shot = self._light_sidebar()
        shot.paste((144,)*3,(24,778,68,798))
        lines = [bridge.OcrLine(x,y-10,154,y+10,n,n) for x,y,n in
                 [(25,661,"A"),(60,708,"Current"),(24,840,"test1"),(24,886,"Wanted"),
                  (24,933,"Other"),(60,1495,"Footer")]]
        for label in ("最近","Recent","Recents",""):
            headings = [bridge.OcrLine(24,778,68,798,label,label)] if label else []
            info = {}
            _, rows = bridge.parse_codex_sidebar_and_header(
                shot,0,0,["A","test1"],True,accessible_lines=lines+headings,diagnostics=info)
            self.assertTrue(775 <= info["recent_y"] <= 790)
            self.assertEqual([(p.name,[t.title for t in p.threads]) for p in rows],[("A",["Current"])])
        pins = [bridge.OcrLine(24,450,68,470,"置顶","置顶")]
        self.assertIsNone(bridge._recent_boundary(shot,pins+lines,360,53))

    def test_other_chat_to_offscreen_light_project_and_header_check(self):
        shot = self._light_sidebar()
        wr = (0,0,*shot.size)
        projects = [bridge.LocalCodexProject(n,n,0,threads=[bridge.LocalCodexThread(n,t)])
                    for n,t in [("test","Other"),("test1","Wanted")]]
        lines = [bridge.OcrLine(24,y,160,y+20,n,n) for y,n in [(840,"test1"),(886,"Wanted")]]
        def page(frame,x,y,**kw):
            info = kw["diagnostics"]
            info.update(light=True,divider=360,width=360,known=True)
            if not pages:
                info["recent_y"] = 787
                pages.append("recent")
                return "", []
            pages.append("project")
            return "", [bridge.SidebarProject("test1",(25,818,104,838),(108,828),
                        [bridge.SidebarThread("Wanted",(60,866,260,886),(160,876))]),
                        bridge.SidebarProject("test",(25,925,100,945),(108,935),
                        [bridge.SidebarThread("Other",(60,972,260,992),(160,982))])]
        self.runner._dispatch_guard = lambda: True
        for after in ("Other","Wanted"):
            pages = []
            with patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                    patch.object(core,"focus_window",return_value=True),patch.object(core,"get_rect_tuple",return_value=wr), \
                    patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                    patch.object(self.runner,"_sidebar_controls",return_value=lines), \
                    patch.object(core,"parse_codex_sidebar_and_header",side_effect=page), \
                    patch.object(core,"header_box",return_value=(390,65,520,110)), \
                    patch.object(self.runner,"_header_control",side_effect=lambda *a: after if ui.click.called else "Other"), \
                    patch.object(core.ImageGrab,"grab",side_effect=lambda bbox,**kw:shot.crop(bbox)), \
                    patch.object(core,"load_codex_local_projects",return_value=projects):
                ok = self.runner._select_project_in_codex(Mock(NativeWindowHandle=0),"test1","Wanted")
                self.assertEqual(ok,after=="Wanted")
                self.assertEqual(pages,["recent","project"])
                ui.scroll.assert_called_once_with(120)
                self.assertLess(ui.moveTo.call_args.args[1],787)
                ui.click.assert_called_once_with(160,876)
                ui.press.assert_not_called()

    def test_light_card_needs_quota_text_before_blocking_send(self):
        shot = Image.new("RGB",(1600,1000),"white")
        draw = ImageDraw.Draw(shot)
        draw.rectangle((400,714,1399,989),outline=(226,)*3,width=2)
        draw.rounded_rectangle((1240,748,1364,800),24,fill=(26,)*3)
        wr = (10,20,1610,1020)
        for text,blocked in [("新聊天",False),("额度重置",False),("使用度已用完 将于01:33重置 新聊天",True),
                             ("使用额度己用完 重置 添加额度",True)]:
            with patch.object(core.ImageGrab,"grab",return_value=shot), \
                    patch.object(bridge,"run_windows_ocr",return_value=[Mock(clean_text=text)]):
                vis,_ = core.locate_composer_visually(wr,check_upper_card_ocr=True)
            self.assertEqual(vis.quota_banner_visual,blocked)
            self.assertEqual(vis.upper_card_rect[3],vis.composer_rect[1])
            self.assertGreater(vis.input_point[1],vis.upper_card_rect[3])
        state = Mock(conversation_locked=False,visual=vis,quota_banner_text=None)
        self.runner._dispatch_guard = lambda: True
        with patch.object(core,"scan_codex_ui",return_value=state),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(self.runner,"_verify_destination",return_value=True),patch.object(core,"pyautogui") as ui, \
                patch.object(core,"paste_text_into_focused_input") as paste:
            result = self.runner._send_instruction_once(Mock(),"test",False,
                core.RunConfig(target_project="A",wait_quota_banner=True),Mock(),"step",False)
            self.assertEqual(result.status,"quota_blocked")
            self.assertFalse(ui.mock_calls)
            paste.assert_not_called()

    def test_light_upper_card_background_not_a_quota_button(self):
        shot = Image.new("RGB",(1600,1000),"white")
        draw = ImageDraw.Draw(shot)
        for y in (710,850):
            draw.rectangle((400,y,1400,y+120),outline=(226,)*3,width=2)
        with patch.object(core.ImageGrab,"grab",return_value=shot):
            vis,_ = core.locate_composer_visually((0,0,*shot.size))
        self.assertIsNotNone(vis.upper_card_rect)
        self.assertFalse(vis.quota_banner_visual)

    def test_pinned_folders_and_touching_first_regular_row(self):
        shot = Image.new("RGB",(1280,764))
        labels = [(198,"置顶"),(218,"Pinned title"),(238,"Pinned folder"),(258,"Thread A"),
                  (278,"项目"),(298,"test1"),(318,"Thread B"),(338,"test"),(358,"Thread C")]
        lines = [bridge.OcrLine(14,y,136,y+20,s,s) for y,s in labels]
        names = ["Pinned folder","test","test1"]
        _, rows = bridge.parse_codex_sidebar_and_header(shot,0,0,names,True,accessible_lines=lines)
        self.assertEqual([(p.name,[t.title for t in p.threads]) for p in rows],
                         [("Pinned folder",["Thread A"]),("test1",["Thread B"]),("test",["Thread C"])])
        _, pins = bridge.parse_codex_sidebar_and_header(shot,0,0,names,True,True,accessible_lines=lines)
        self.assertEqual([t.title for t in pins[0].threads],["Pinned title","Thread A"])

    def test_visible_folder_controls_do_not_require_ocr_or_scroll(self):
        shot = Image.new("RGB",(1280,764))
        projects = [bridge.LocalCodexProject(str(idx),name,idx) for idx,name in enumerate(["test","test1"])]
        lines = [bridge.OcrLine(12,y,58,y+12,n,n) for y,n in [(382,"项目"),(408,"3 testl"),(460,"test")]]
        controls = [bridge.OcrLine(6,y,166,y+23,n,n) for y,n in [(380,"项目"),(403,"test1"),(455,"test")]]
        with patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,*shot.size)),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(bridge,"run_windows_ocr",return_value=lines) as ocr, \
                patch.object(self.runner,"_sidebar_controls",return_value=controls) as fallback, \
                patch.object(core,"load_codex_local_projects",return_value=projects):
            hit = self.runner._locate_project_in_sidebar(Mock(),"test1")[0]
            self.assertEqual((hit.name,hit.center[1]),("test1",414))
            fallback.assert_called_once()
            ocr.assert_not_called()
            self.assertFalse(ui.mock_calls)

    @staticmethod
    def _tree_node(kind, name, rect, *children):
        node = Mock(ControlTypeName=kind,Name=name,IsOffscreen=False,IsEnabled=True,IsKeyboardFocusable=True)
        node.BoundingRectangle = Mock(left=rect[0],top=rect[1],right=rect[2],bottom=rect[3])
        node.GetChildren.return_value = list(children)
        return node

    def test_deep_electron_rows_and_editor_work_without_ocr(self):
        node = self._tree_node
        frame = Image.new("RGB",(1369,931),(24,)*3)
        frame.paste((31,)*3,(0,0,260,931))
        frame.paste((45,)*3,(0,35,1369,36))
        wr = (-1469,60,-100,991)
        folder = node("ButtonControl","Project",(-1461,385,-1227,415))
        folder.GetParentControl.return_value = Mock(ControlTypeName="ListItemControl")
        title = node("ButtonControl","My title",(-1461,416,-1227,446),
                     node("TextControl","My title",(-1429,421,-1298,440)))
        edit = node("EditControl","",(-1010,891,-298,931))
        toolbar = node("ButtonControl","GPT",(-510,939,-366,967))
        stop = node("ButtonControl","停止",(-322,939,-294,967))
        body = node("GroupControl","",(-1208,-2400,-100,1050),
                    node("TextControl","额度已用完",(-1100,760,-450,780)))
        win = node("GroupControl","",wr,folder,title,body,edit,toolbar,stop)
        for _ in range(31):
            win = node("GroupControl","",wr,win)
        with patch.object(core,"_window_rect",return_value=wr), \
                patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"locate_composer_visually",return_value=(None,frame)), \
                patch.object(bridge,"run_windows_ocr",side_effect=AssertionError("unexpected OCR")) as ocr:
            rows,info,controls = self.runner._sidebar_page(win,wr,frame,["Project"],["My title"],
                                                         project="Project",title="My title")
            self.assertEqual(info["source"],"UIA")
            self.assertEqual(len(controls),2)
            self.assertEqual(rows[0].threads[0].center,(-1344,431))
            state = core.scan_codex_ui(win,check_network_ocr=True,check_quota_ocr=True)
            self.assertIs(state.input_control,edit)
            self.assertTrue(state.stop_button_detected)
            self.assertIsNone(state.quota_banner_text)
            self.assertEqual(core.resolve_input_click_point(state)[-1],"uia-edit")
            ocr.assert_not_called()

    def test_partial_controls_override_wrong_ocr_on_same_row(self):
        shot = Image.new("RGB",(1280,764))
        ui = [bridge.OcrLine(8,401,160,423,"Other","Other",True)]
        lines = [bridge.OcrLine(14,405,99,419,"Project","Project"),
                 bridge.OcrLine(40,436,130,450,"Wanted","Wanted")]
        with patch.object(self.runner,"_sidebar_controls",return_value=ui), \
                patch.object(bridge,"run_windows_ocr",return_value=lines) as ocr:
            rows,info,_ = self.runner._sidebar_page(Mock(),(0,0,*shot.size),shot,
                                                    ["Project","Other"],["Wanted"],project="Project",title="Wanted")
            self.assertEqual(info["source"],"UIA + OCR")
            self.assertEqual([p.name for p in rows],["Other"])
            self.assertEqual(rows[0].threads[0].title,"Wanted")
            ocr.assert_called_once()

    def test_multiple_live_editors_never_pick_one_by_rank(self):
        node = self._tree_node
        fields = [node("EditControl","",(440,y,970,y+25)) for y in (735,805)]
        win = node("WindowControl","",(0,0,1369,931),*fields)
        state = core._scan_codex_ui_once(win)
        self.assertTrue(state.multiple_editors)
        self.assertIsNone(core.resolve_input_click_point(state,allow_fallback=True))
        fields[0].IsOffscreen = True
        state = core._scan_codex_ui_once(win)
        self.assertFalse(state.multiple_editors)
        self.assertIs(state.input_control,fields[1])
        self.assertEqual(core.resolve_input_click_point(state)[-1],"uia-edit")

    def test_visible_network_status_takes_precedence_over_ocr(self):
        node = self._tree_node
        win = node("WindowControl","",(0,0,1369,931),
                   node("StatusBarControl","正在重新连接",(440,680,970,710)),
                   node("EditControl","",(440,810,970,840)))
        with patch.object(core,"locate_composer_visually",return_value=(None,Image.new("RGB",(1369,931)))), \
                patch.object(bridge,"run_windows_ocr",side_effect=AssertionError) as ocr:
            self.assertTrue(core.scan_codex_ui(win,check_network_ocr=True).network_warning)
            ocr.assert_not_called()

    def test_localized_mode_and_project_bound_new_chat_controls(self):
        node = self._tree_node
        wr = (0,0,1369,931)
        label = node("ButtonControl","切换模式，当前模式：Codex",(10,43,98,75))
        button = node("ButtonControl","在 Project 中开始新聊天",(214,330,234,350))
        heading = node("TextControl","我们应该在 Project 中做些什么？",(510,350,850,386))
        heading.GetPropertyValue.return_value = "heading"
        win = node("WindowControl","",wr,label,button,heading)
        project = bridge.SidebarProject("Project",(8,325,242,355),(125,340))
        with patch.object(core.auto,"WalkControl",return_value=[(label,19)]), \
                patch.object(core,"run_windows_ocr") as ocr,patch.object(core,"verify_new_chat_project_via_ocr") as fallback:
            self.assertEqual(self.runner._navigation_items(win,wr)[0][0],"codex")
            self.assertEqual(self.runner._nav_label("切换模式，当前模式：ChatGPT"),"chatgpt")
            self.assertEqual(self.runner._project_compose_control(win,wr,project,260),(224,340))
            self.assertTrue(self.runner._new_chat_bound(win,wr,None,"Project"))
            self.assertFalse(self.runner._new_chat_bound(win,wr,None,"Pro"))
            fallback.assert_not_called()
            ocr.assert_not_called()
            button.Name = "在 Project2 中开始新聊天"
            with self.assertRaises(mi.InstanceWindowError):
                self.runner._project_compose_control(win,wr,project,260)

    def test_incomplete_editor_preserves_ocr_warning_fallback(self):
        shot = Image.new("RGB",(1280,764))
        win = self._tree_node("WindowControl","",(0,0,*shot.size))
        with patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(core,"conversation_locked_via_ocr",return_value=True) as check, \
                patch.object(core,"find_bottom_toolbar_anchor_via_ocr",return_value=None):
            state = core.scan_codex_ui(win,check_network_ocr=True)
            self.assertTrue(state.conversation_locked)
            check.assert_called_once_with(shot)

    def test_complete_pinned_or_folder_miss_does_not_sweep_entire_list(self):
        shot = Image.new("RGB",(1280,764))
        projects = [bridge.LocalCodexProject(str(idx),name,idx) for idx,name in enumerate(["test","test1"])]
        projects[0].threads = [bridge.LocalCodexThread("id","Missing")]
        lines = [bridge.OcrLine(12,y,58,y+12,n,n) for y,n in
                 [(210,"置顶"),(260,"Other"),(382,"项目"),(408,"test"),(460,"test1")]]
        with patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,*shot.size)),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(bridge,"run_windows_ocr",return_value=lines),patch.object(self.runner,"_sidebar_controls",return_value=[]), \
                patch.object(core,"load_codex_local_projects",return_value=projects):
            for arg in ("pinned_title","wanted_title"):
                self.assertIsNone(self.runner._locate_project_in_sidebar(Mock(),"test",**{arg:"Missing"})[0])
            self.assertFalse(ui.mock_calls)

    def test_bottom_return_to_top_then_down(self):
        local = bridge.LocalCodexProject("p","A",0)
        wr = (0,0,1600,1000)
        shot = Image.new("RGB",(1600,1000))
        match = bridge.SidebarProject("A",(0,0,0,0),(100,450))
        pages = [("", [bridge.SidebarProject("AA",(0,0,0,0),(100,450))])]*4 + [("",[match])]
        with patch.object(self.runner,"_restore_project_navigation",return_value=False), \
                patch.object(self.runner,"_sidebar_controls",return_value=[]), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",return_value=wr),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(core,"parse_codex_sidebar_and_header",side_effect=pages), \
                patch.object(core,"load_codex_local_projects",return_value=[local,bridge.LocalCodexProject("q","AA",1)]) as load:
            hit = self.runner._locate_project_in_sidebar(Mock(),"A",codex_home=self.home)
            self.assertIs(hit[0],match)
            load.assert_called_once_with(self.home)
            self.assertEqual([c.args[0] for c in ui.scroll.call_args_list],[240,240,-240])

    def test_adaptive_sidebar_rejects_main_pane(self):
        shot = Image.new("RGB",(1600,900), "white")
        self.assertIsNone(bridge.detect_sidebar_right_x(shot))
        shot.paste((190,190,190),(0,0,251,900))
        self.assertEqual(bridge.detect_sidebar_right_x(shot),251)
        lines = [bridge.OcrLine(20,242,100,270,"A","A"),bridge.OcrLine(252,300,269,320,"B","B")]
        info = {}
        with patch.object(bridge,"run_windows_ocr",return_value=lines):
            _, rows = bridge.parse_codex_sidebar_and_header(shot,0,0,["A","B"],sidebar_only=True,diagnostics=info)
        self.assertEqual([p.name for p in rows],["A"])
        self.assertEqual(info["width"],251)

    def test_unknown_sidebar_no_blind_scroll_and_uia_fallback(self):
        wr = (0,0,1600,850)
        shot = Image.new("RGB",(1600,850))
        local = bridge.LocalCodexProject("p","A",0)
        visible = Mock(Name="A", ControlTypeName="ButtonControl", IsOffscreen=False)
        wrong = Mock(Name="A", ControlTypeName="ButtonControl", IsOffscreen=False)
        hidden = Mock(Name="A", ControlTypeName="ButtonControl", IsOffscreen=True)
        with patch.object(self.runner,"_restore_project_navigation",return_value=False), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",side_effect=lambda c: (15,250,180,286) if c is visible else
                             (600,250,810,283) if c is wrong else wr),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(bridge,"run_windows_ocr",return_value=[]), \
                patch.object(core,"load_codex_local_projects",return_value=[local]):
            win = Mock()
            win.GetChildren.return_value = [wrong,hidden]
            self.assertIsNone(self.runner._locate_project_in_sidebar(win,"A")[0])
            win.GetChildren.return_value = [visible]
            self.assertEqual(self.runner._locate_project_in_sidebar(win,"A")[0].name,"A")
            self.assertFalse(ui.mock_calls)

    def test_thread_below_fold_one_notch(self):
        wr = (0,0,1600,1000)
        shot = Image.new("RGB",(1600,1000))
        local = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("t","Wanted")])
        title = bridge.SidebarThread("Wanted",(0,0,1,1),(100,680))
        row = bridge.SidebarProject("A",(0,0,1,1),(100,620))
        last = bridge.SidebarProject("A",(0,0,1,1),(100,450),[title])
        with patch.object(self.runner,"_sidebar_controls",return_value=[]), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"get_rect_tuple",return_value=wr),patch.object(core,"focus_window",return_value=True), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"locate_composer_visually",return_value=(None,shot)), \
                patch.object(core,"parse_codex_sidebar_and_header",side_effect=[("",[row]),("",[row]),("",[last])]), \
                patch.object(core,"load_codex_local_projects",return_value=[local]):
            self.assertIs(self.runner._locate_project_in_sidebar(Mock(),"A",wanted_title="Wanted")[0],last)
            ui.scroll.assert_called_once_with(-120)

    def test_pinned_and_side_threads(self):
        self.runner._dispatch_guard = lambda: True
        self.home.mkdir()
        db = sqlite3.connect(self.home / "state_5.sqlite")
        db.executescript("""
            CREATE TABLE projects(id,name,position,updated_at_ms);
            INSERT INTO projects VALUES('a','alpha',1,1);
            CREATE TABLE threads(id, name, title, project_id, cwd, updated_at_ms, is_pinned, archived, attached_thread_parent_id, thread_source);
            INSERT INTO threads VALUES ('1','main','','a','dir',1,1,0,NULL,'user'),
                ('2','side','','a','dir',2,0,0,'1','user'),('3','child','','a','dir',3,0,0,NULL,'subagent'),
                ('4','gone','','a','dir',4,0,1,NULL,'user');
        """)
        db.close()
        chats = bridge.load_codex_local_projects(self.home)[0].threads
        self.assertEqual([t.title for t in chats],["main"])
        self.assertTrue(chats[0].is_pinned)
        shot = Image.new("RGB",(1250,900))
        lines = [bridge.OcrLine(30,y,110,y+24,s,s) for y,s in [(150,"置顶"),(200,"main"),(250,"项目"),(300,"other")]]
        with patch.object(bridge,"run_windows_ocr",return_value=lines):
            _, parsed = bridge.parse_codex_sidebar_and_header(shot,0,0,pinned_only=True,sidebar_only=True)
        self.assertEqual([t.title for t in parsed[0].threads],["main"])
        with patch.object(self.runner,"_locate_project_in_sidebar",return_value=(parsed[0],Mock(),"",[])) as locate, \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(core,"pyautogui") as ui,patch.object(self.runner,"_verify_destination",return_value=True):
            self.assertTrue(self.runner._select_project_in_codex(Mock(),"alpha",codex_home=self.home))
            self.assertEqual(locate.call_args.kwargs["pinned_title"],"main")
            ui.click.assert_called_once_with(70,212)
            self.assertFalse(self.runner._select_project_in_codex(Mock(),"alpha","side",codex_home=self.home))

    def test_avoid_dot_popup_and_other_pids(self):
        root = Mock()
        def window(title,pid):
            return Mock(Name=title,ProcessId=pid,NativeWindowHandle=0,ControlTypeName="WindowControl")
        main = window("Codex",1)
        root.GetChildren.return_value = [window("Dot",1),window("Codex",2),main]
        with patch.object(core.auto,"GetRootControl",return_value=root),patch.object(core,"desktop_windows",return_value={}), \
                patch.object(core,"get_process_info",return_value=("ChatGPT.exe","openai.codex")), \
                patch.object(core,"get_rect_tuple",return_value=(0,0,800,600)):
            self.assertIs(core.find_codex_window(allowed_pids={1})[0],main)
            with self.assertRaises(RuntimeError):
                core.find_codex_window(allowed_pids=set())

    def test_dot_restore_named_nav_only(self):
        name = Mock(ControlTypeName="TabItemControl",Name="Codex",IsOffscreen=False)
        dot = Mock(ControlTypeName="ButtonControl",Name="Dot",IsOffscreen=False)
        with patch.object(core.auto,"WalkControl",return_value=[(dot,1),(name,1)]),patch.object(core,"pyautogui") as ui, \
                patch.object(core,"get_rect_tuple",side_effect=lambda c:(20,30,120,50) if c is name else (0,0,1000,800)), \
                patch.object(self.runner,"_sleep"),patch.object(self.runner,"_foreground",return_value=True):
            self.assertTrue(self.runner._restore_project_navigation(Mock()))
            ui.click.assert_called_once_with(70,40)

    def test_chatgpt_with_ready_input_switches_first_and_checks_result(self):
        win, mgr = Mock(), Mock()
        mgr.get_default_instance.return_value.is_default = True
        mgr.find_running_instance_pids.return_value = {10}
        chat = ("chatgpt","ocr",60,72)
        entry = ("codex","MenuItemControl",90,155)
        label = ("codex","ButtonControl",60,72)
        with patch.object(core,"get_rect_tuple",return_value=(0,0,1600,950)),patch.object(core,"pyautogui") as ui, \
                patch.object(core,"focus_window",return_value=True),patch.object(self.runner,"_foreground",return_value=True), \
                patch.object(core,"find_codex_window",return_value=(win,"","")) as find,patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_navigation_items",side_effect=[[chat],[chat],[chat,entry],[label]]), \
                patch.object(core,"scan_codex_ui",return_value=Mock(input_control=Mock())) as scan:
            self.runner._ensure_codex_open("","","",multi_mgr=mgr)
            self.assertEqual([c.args for c in ui.click.call_args_list],[(60,72),(90,155)])
            self.assertEqual(find.call_count,2)
            scan.assert_called_once()

    def test_product_menu_ocr_and_wrong_window_fail_closed(self):
        wr = (0,0,1600,1000)
        chat = bridge.OcrLine(20,60,100,80,"","Chat GPT v")
        target = bridge.OcrLine(45,140,130,160,"","Codex")
        body = bridge.OcrLine(230,250,310,270,"","Codex")
        header = bridge.OcrLine(25,60,105,80,"","Codex")
        with patch.object(core.auto,"WalkControl",return_value=[]),patch.object(core,"get_rect_tuple",return_value=wr), \
                patch.object(core.ImageGrab,"grab",return_value=Mock()),patch.object(self.runner,"_sleep"), \
                patch.object(core,"run_windows_ocr",side_effect=[[chat],[chat,target,body],[header],[header]]), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(core,"pyautogui") as ui:
            self.assertTrue(self.runner._restore_project_navigation(Mock()))
            self.assertFalse(self.runner._restore_project_navigation(Mock()))
            self.assertEqual([c.args for c in ui.click.call_args_list],[(60,70),(87,150)])
        with patch.object(core,"get_rect_tuple",return_value=wr),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_navigation_items",return_value=[("chatgpt","ocr",60,72)]), \
                patch.object(self.runner,"_foreground",side_effect=[True,False]),patch.object(core,"pyautogui") as ui:
            with self.assertRaises(mi.InstanceWindowError):
                self.runner._restore_project_navigation(Mock())
            self.assertFalse(ui.mock_calls)

    def test_product_menu_no_unique_option_no_second_click(self):
        chat = ("chatgpt","ButtonControl",60,75)
        choices = [("codex","TextControl",80,145),("codex","TextControl",90,260)]
        with patch.object(core,"get_rect_tuple",return_value=(0,0,1600,1000)),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_navigation_items",side_effect=[[chat],choices,choices,choices]), \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(core,"pyautogui") as ui:
            with self.assertRaises(mi.InstanceWindowError):
                self.runner._restore_project_navigation(Mock())
            ui.click.assert_called_once_with(60,75)

    def _receipt_fixture(self):
        path = self.root / "messages.jsonl"
        sent = time.time()
        def record(kind, **payload):
            return json.dumps({"type":kind, "timestamp":bridge.datetime.fromtimestamp(sent).isoformat(),
                               "payload":payload}) + "\n"
        start = record("event_msg", type="task_started", turn_id="new")
        path.write_bytes(start.encode())
        before = bridge.CodexWorkStatus(False, "target", "A", rollout_path=str(path),
                                       file_size=path.stat().st_size)
        def append(body):
            path.write_bytes((start + body).encode())
            return core.replace(before, is_working=True, file_size=path.stat().st_size,
                                file_mtime=sent, last_event="task_started")
        return record, start, before, sent, append

    def test_receipt_multiline_hard_breaks_preserve_literal_backslashes(self):
        record, start, before, sent, append = self._receipt_fixture()
        plain = "first\r\nC:\\work\\notes\r\nfinal"
        for actual in ("first\nC:\\work\\notes\nfinal\n", "first\\\r\nC:\\work\\notes\\\r\nfinal\n"):
            current = append(start + record("event_msg",type="user_message",message=actual))
            self.assertTrue(bridge.rollout_confirms_prompt(current,before,sent,plain))
            self.assertFalse(bridge.rollout_confirms_prompt(current,current,sent,plain))
            self.assertFalse(bridge.rollout_confirms_prompt(current,before,sent+5,plain))
            for other in ("first\nC:worknotes\nfinal", "first C:\\work\\notes final",
                          "first\nC:\\work\\notes\nFINAL", "first\nC:\\work\\notes\n\nfinal",
                          "first\nC:\\work\\notes\nfinal!", "first\nC:\\work\\notes\nfinal\\"):
                self.assertFalse(bridge.rollout_confirms_prompt(current,before,sent,other))
        self.assertFalse(bridge._matches_rollout_input("a\nb","a\\\nb"))
        self.assertFalse(bridge._matches_rollout_input("a\\nb","a\nb"))
        self.assertTrue(bridge._matches_rollout_input("a\\\nb","a\\\nb"))

    def test_completed_user_message_requires_turn_and_thread(self):
        record, start, before, sent, append = self._receipt_fixture()
        def completed(thread="target",turn="new",kind="UserMessage",text="a\\\nb\n"):
            return record("event_msg",type="item_completed",thread_id=thread,turn_id=turn,
                          item={"type":kind,"content":[{"type":"text","text":text}]})
        def matches(body):
            return bridge.rollout_confirms_prompt(append(body),before,sent,"a\nb")
        self.assertTrue(matches(start+completed()))
        self.assertFalse(matches(completed()))
        wrong_start = record("event_msg",type="task_started",thread_id="other",turn_id="new")
        self.assertFalse(matches(wrong_start+completed()))
        self.assertFalse(matches(start+completed(text="<environment_context>test</environment_context>")))
        for bad in (completed(thread="other"),completed(turn="old"),completed(thread=""),
                    completed(turn=""),completed(kind="AgentMessage"),completed(text="a\\\nX\n")):
            self.assertFalse(matches(start+bad))
        self.assertFalse(matches(start+record("event_msg",type="turn_aborted")+completed()))
        self.assertFalse(matches(start+completed()+record("event_msg",type="user_message",message="other")))
        self.assertFalse(matches(start+record("event_msg",type="user_message",message="a\nb",turn_id="old")))
        self.assertTrue(matches(start+completed()+record("event_msg",type="task_complete")))

    def test_submit_once_accepts_editor_serialization_and_consumes_one_repeat(self):
        record, start, before, sent, append = self._receipt_fixture()
        prompt = "甲"*78+"\n"+"乙"*24
        stored = prompt.replace("\n","\\\n")+"\n"
        self.assertEqual((len(prompt),len(stored)),(103,105))
        response = record("response_item",type="message",role="user",
                          content=[{"type":"input_text","text":stored}])
        completed = record("event_msg",type="item_completed",thread_id="target",turn_id="new",
                           item={"type":"UserMessage","content":[{"type":"text","text":stored}]})
        cur = append(start+response+completed)
        self.runner._thread_id = "target"
        self.runner._dispatch_guard = lambda: True
        self.runner.set_prompt_queue([dict(text=prompt,project="A",repeat_count=2)])
        item = self.runner._snapshot_queue_items()[0]
        with patch.object(self.runner,"_verify_destination",return_value=True),patch.object(core.time,"time",return_value=sent), \
                patch.object(core,"get_codex_work_status",side_effect=[before,cur]) as work, \
                patch.object(core,"pyautogui") as ui,patch.object(self.runner,"_sleep") as sleep:
            result = self.runner._submit_once_and_confirm(Mock(),"enter","step",prompt,before,
                                                           core.RunConfig(target_project="A"),self.home)
            self.assertEqual(result.status,"confirmed")
            self.assertEqual(work.call_args.kwargs["codex_dir"],self.home)
            sleep.assert_not_called()
            ui.press.assert_called_once_with("enter")
            ui.click.assert_not_called()
        _,remaining = self.runner._pop_item_matching(item)
        self.assertEqual(remaining[0]["repeat_count"],1)
        self.assertEqual(remaining[0]["text"],prompt)

    def test_wrong_rollout_and_unknown_state_are_not_receipts(self):
        self.runner._thread_id = "thread"
        pre = bridge.CodexWorkStatus(False)
        wrong = bridge.CodexWorkStatus(True,"other","A",last_event="task_started",file_mtime=time.time())
        path = self.root / "rollout.jsonl"
        stamp = bridge.datetime.now().isoformat()
        def record(kind, **payload):
            return json.dumps({"timestamp":stamp,"type":kind,"payload":payload})+"\n"
        start = record("event_msg",type="task_started")
        context = record("response_item",type="message",role="user",content=[
            dict(type="input_text",text="<environment_context>test</environment_context>")])
        prompt = record("response_item",type="message",role="user",content=[dict(type="input_text",text="job")])
        correct = bridge.CodexWorkStatus(True,"thread","A",rollout_path=str(path),last_event="task_started",file_mtime=time.time())
        for body in (start, start+context, prompt, start+prompt.replace("job","other")):
            path.write_text(body)
            self.assertFalse(bridge.rollout_confirms_prompt(correct,pre,time.time(),"job"))
        path.write_text(start+record("event_msg",type="user_message",message="job"))
        self.assertTrue(bridge.rollout_confirms_prompt(correct,pre,time.time(),"job"))
        path.write_text(start+context+prompt)
        self.assertFalse(bridge.rollout_confirms_prompt(correct,core.replace(correct,file_size=path.stat().st_size),time.time(),"job"))
        with patch.object(core,"get_codex_work_status",side_effect=[wrong,bridge.CodexWorkStatus(True,last_event="state_unavailable"),correct]), \
                patch.object(self.runner,"_sleep") as sleep:
            self.assertTrue(self.runner._wait_rollout_started(pre,time.time(),"A","","job",codex_home=self.home))
            self.assertEqual(sleep.call_count,2)

    def test_refresh_does_not_pop_wait(self):
        self.runner.request_refresh()
        with patch.object(core,"is_workstation_locked",return_value=False), \
                patch.object(core.time,"monotonic", side_effect=[1,3]):
            self.assertEqual(self.runner._wait_queue_delay(1,Mock()),"done")

    def test_fifo_and_wait(self):
        a = core.QueueItem(project="A",min_hourly_pct=85)
        b = core.QueueItem(project="a")
        wait = core.QueueItem(kind="wait",delay_sec=1)
        c = core.QueueItem(project="C")
        self.assertFalse(self.plan([a,b,wait,c])["ready"])
        self.assertEqual(self.plan([a,b,c])["index"],2)
        self.assertFalse(self.plan([wait,c])["ready"])

    def test_hidden_and_unusable_never_fallback(self):
        item = core.QueueItem(project="A", target_account_id="missing",target_account_email="a")
        plan = self.plan([item], hidden_ids={"missing"})
        self.assertFalse(plan["ready"])
        self.assertTrue(plan["blockers"])
        self.assertIsNone(plan["earliest_rec_ts"])
        self.a.is_subscription_invalid = True
        self.assertTrue(self.plan([item])["blockers"])

    def test_weekly_threshold_unknown_and_reset(self):
        self.a.weekly_pct = None
        self.assertFalse(self.a.meets_quota_threshold(0,20))
        self.a.weekly_pct = self.a.hourly_pct = 0
        self.a.weekly_reset_at = 120
        self.assertIsNone(self.a.next_recovery_ts_for(now_ts=100))
        self.a.hourly_reset_at = 130
        self.assertEqual(self.a.next_recovery_ts_for(now_ts=100),130)

    def test_no_fallback_pop(self):
        self.runner.set_prompt_queue([core.QueueItem(kind="wait",delay_sec=10)])
        popped, remaining = self.runner._pop_item_matching(core.QueueItem(text="gone"))
        self.assertIsNone(popped)
        self.assertEqual(remaining[0]["kind"],"wait")

    def test_work_beyond_first_30_cross_home(self):
        homes = [self.home,self.instances]
        for home,name in zip(homes,["A","renamed"]):
            home.mkdir()
            with sqlite3.connect(home / "state_5.sqlite") as db:
                db.executescript("""
                    CREATE TABLE projects (id TEXT,name TEXT,position INTEGER,updated_at_ms INTEGER);
                    CREATE TABLE project_roots(project_id TEXT,path TEXT,position INTEGER);
                    CREATE TABLE threads(id TEXT,project_id TEXT,cwd TEXT,name TEXT,title TEXT,rollout_path TEXT,updated_at_ms INTEGER,archived INTEGER,is_pinned INTEGER);
                """)
                db.execute("INSERT INTO projects VALUES ('p',?,0,0)",(name,))
                db.execute("INSERT INTO project_roots VALUES ('p','root',0)")
                if home == self.instances:
                    for i in range(35):
                        rp = home / f"{i}.jsonl"
                        rp.write_text(json.dumps({"type":"event_msg","payload":{"type":"task_started" if i==0 else "task_complete"}}))
                        db.execute("INSERT INTO threads VALUES (?,'p','root','chat','',?,?,0,0)", (str(i),str(rp),i))
            db.close()
        self.assertTrue(bridge.get_codex_work_status("A","another",scope="project",codex_homes=homes).is_working)
        self.assertFalse(bridge.get_codex_work_status("B",scope="project",codex_homes=homes).is_working)

    def test_db_failure_block_and_pending_rollout(self):
        self.home.mkdir()
        bad = self.home / "state_5.sqlite"
        bad.write_bytes(b"not a DB")
        self.assertTrue(bridge.get_codex_work_status(codex_dir=self.home).is_working)
        bad.unlink()
        folder = self.home / time.strftime("sessions/%Y/%m/%d")
        folder.mkdir(parents=True)
        (folder / "rollout-test.jsonl").write_text(json.dumps({"type":"event_msg","payload":{"type":"task_started"}}))
        self.assertTrue(bridge.get_codex_work_status("A",scope="project",codex_dir=self.home).is_working)

    def test_screenshot_reproduction_no_paste_no_send_no_pop(self):
        cfg = core.RunConfig(prompt_queue=[core.QueueItem(text="instruction",project="A")], use_relayshift=False)
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core, "NativeAccountManager") as am_cls, \
                patch.object(core, "CodexMultiInstanceManager") as mm_cls, patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core, "get_codex_work_status", return_value=bridge.CodexWorkStatus(False)), \
                patch.object(self.runner, "_ensure_codex_open", return_value=(Mock(ProcessId=123), "", "")), \
                patch.object(self.runner, "_foreground", return_value=True), \
                patch.object(core,"focus_window",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner, "_wait_for_unlock", return_value=True), \
                patch.object(self.runner, "_select_project_in_codex", return_value=False) as select, \
                patch.object(self.runner, "_send_instruction_once") as send, \
                patch.object(self.runner, "_wait_until", side_effect=core.TaskStoppedError), \
                patch.object(core, "pyautogui") as ui,patch.object(core, "KeepAwake"):
            mm_cls.return_value.find_running_instance_pids.return_value = {123}
            mm_cls.return_value.get_default_instance.return_value = mi.CodexInstanceHandle("", "", self.home, self.home, True)
            am_cls.return_value.map_legacy_ids.return_value = []
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            self.assertEqual(select.call_count,2)
            self.assertEqual([c.kwargs["max_scroll_pages"] for c in select.call_args_list],[72,4])
            send.assert_not_called()
            self.assertFalse(ui.mock_calls)
            self.assertEqual(len(self.runner.get_prompt_queue()),1)

    def test_bound_account_reselects_once_but_never_follows_changed_login(self):
        item = core.QueueItem(text="instruction",project="A",thread="Title",target_account_id="a")
        cfg = core.RunConfig(prompt_queue=[item],account_backend="native",multi_account_parallel=False)
        local = bridge.LocalCodexProject("p","A",0,threads=[bridge.LocalCodexThread("t","Title")])
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core,"NativeAccountManager") as am, \
                patch.object(core,"CodexMultiInstanceManager") as mm,patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core,"load_codex_local_projects",return_value=[local]), \
                patch.object(self.runner,"_ensure_codex_open",return_value=(Mock(ProcessId=123),"","")) as launch, \
                patch.object(self.runner,"_foreground",return_value=True),patch.object(self.runner,"_sleep"), \
                patch.object(self.runner,"_wait_for_unlock",return_value=True),patch.object(core,"focus_window",return_value=True), \
                patch.object(self.runner,"_select_project_in_codex",side_effect=[False,True]) as select, \
                patch.object(self.runner,"_send_instruction_once",return_value=core.SendOutcome("confirmed","")) as send, \
                patch.object(self.runner,"_wait_until",side_effect=core.TaskStoppedError), \
                patch.object(core,"pyautogui") as ui,patch.object(core,"KeepAwake"):
            mm.return_value.find_running_instance_pids.return_value = {123}
            mm.return_value.get_default_instance.return_value = mi.CodexInstanceHandle("a","a",self.home,self.home,True)
            am.return_value.default_codex_home = self.home
            am.return_value.map_legacy_ids.return_value = []
            am.return_value.list_accounts.return_value = ([self.a],"a")
            am.return_value.get_bound_account_id.side_effect = lambda home=None: "b" if home else "a"
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            select.assert_not_called()
            send.assert_not_called()
            self.assertEqual(self.runner._peek_head_item(),item)
            launch.reset_mock()
            am.return_value.get_bound_account_id.side_effect = None
            am.return_value.get_bound_account_id.return_value = "a"
            self.assertEqual(self.runner.run(cfg),0)
            launch.assert_called_once()
            self.assertEqual([c.kwargs["expected_id"] for c in select.call_args_list],["t","t"])
            self.assertEqual([c.kwargs["max_scroll_pages"] for c in select.call_args_list],[72,4])
            send.assert_called_once()
            self.assertEqual(self.runner.get_prompt_queue(),[])
            self.assertFalse(ui.mock_calls)

    def test_window_conflict_uses_short_wait_not_network_backoff(self):
        cfg = core.RunConfig(prompt_queue=[core.QueueItem(text="test",project="A")],use_relayshift=False,
                             multi_account_parallel=False)
        with patch.object(core.Path,"home",return_value=self.root),patch.object(core,"NativeAccountManager") as am_cls, \
                patch.object(core,"CodexMultiInstanceManager"),patch.object(core.auto,"UIAutomationInitializerInThread"), \
                patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(self.runner,"_ensure_codex_open",side_effect=mi.InstanceWindowError("multiple")), \
                patch.object(self.runner,"_wait_for_unlock",return_value=True), \
                patch.object(self.runner,"_send_instruction_once") as send,patch.object(core,"KeepAwake"), \
                patch.object(self.runner,"_wait_until",side_effect=core.TaskStoppedError) as wait:
            am_cls.return_value.map_legacy_ids.return_value = []
            with self.assertRaises(core.TaskStoppedError):
                self.runner.run(cfg)
            self.assertEqual(wait.call_args.kwargs["phase"],"等待窗口就绪")
            self.assertLessEqual(wait.call_args.args[0].timestamp()-time.time(),16)
            self.assertEqual(len(self.runner.get_prompt_queue()),1)
            send.assert_not_called()

    def test_select_title_not_found_duplicate_or_wrong_header(self):
        self.runner._dispatch_guard = lambda: True
        proj = bridge.SidebarProject("A", (0,0,1,1), (0,0), [bridge.SidebarThread("Title",(0,0,1,1),(0,0))])
        local = bridge.LocalCodexProject("1","A",0,threads=[bridge.LocalCodexThread("t","Title")])
        with patch.object(self.runner, "_locate_project_in_sidebar", return_value=(proj,local,"Title",[])), \
                patch.object(core, "load_codex_local_projects", return_value=[local]) as load, \
                patch.object(core, "pyautogui") as ui, patch.object(self.runner, "_foreground", return_value=True), \
                patch.object(self.runner, "_sleep"), patch.object(self.runner, "_verify_destination", return_value=False) as verify:
            self.assertFalse(self.runner._select_project_in_codex(Mock(),"A","missing",codex_home=self.home))
            ui.click.assert_not_called()
            self.assertFalse(self.runner._select_project_in_codex(Mock(),"A","Title",codex_home=self.home))
            load.assert_called_with(self.home)
            verify.assert_called_once()
            local.threads.append(bridge.LocalCodexThread("u","Title"))
            self.assertFalse(self.runner._select_project_in_codex(Mock(),"A","Title",codex_home=self.home))
            ui.click.assert_called_once()

    def test_new_chat_requires_bound_heading(self):
        shot = Image.new("RGB",(200,200))
        for title, valid in [("我们应该在 A 中做些什么",True),("我们应该在 AB 中做些什么",False),("随心输入 历史消息 A",False)]:
            with patch.object(bridge,"run_windows_ocr",return_value=[Mock(clean_text=title)]):
                self.assertEqual(bridge.verify_new_chat_project_via_ocr(shot,"A")[0],valid)

    def test_focus_lost_at_submit(self):
        with patch.object(self.runner,"_verify_destination",return_value=True),patch.object(core,"get_codex_work_status",return_value=bridge.CodexWorkStatus(False)), \
                patch.object(core,"pyautogui") as ui:
            result = self.runner._submit_once_and_confirm(Mock(),"enter","","",bridge.CodexWorkStatus(False),core.RunConfig(target_project="A"))
            self.assertEqual(result.status,"target_mismatch")
            self.assertFalse(ui.mock_calls)


class UpdateTests(Sandbox):
    def test_portable_and_installed_side_by_side(self):
        installed, portable = self.root/"安装 [v]", self.root/"便携 [v]"
        for folder in (installed, portable):
            folder.mkdir()
            for name in ("unins000.exe","unins000.dat"):
                (folder/name).touch()
        exe = dict(name="CodexAutoRunner-v2.0.4.exe",browser_download_url="https://github.com/example/setup")
        zip_ = dict(name="CodexAutoRunner-v2.0.4-Win64.zip",browser_download_url="https://github.com/example/zip")
        old = dict(exe,name="CodexAutoRunner-Setup-v2.0.4.exe")
        with patch.object(upd,"_registered_install_dirs",return_value=[installed]),patch.object(upd.subprocess,"Popen") as launch:
            for setup in (old,exe):
                assets = [zip_,setup]
                self.assertEqual(upd.select_best_release_asset(assets,True,installed)[0],setup["name"])
                self.assertEqual(upd.select_best_release_asset(assets,True,portable)[0],zip_["name"])
                self.assertEqual(upd.select_best_release_asset(assets,False,installed)[0],zip_["name"])
                self.assertEqual(upd.select_best_release_asset([setup],True,portable)[0],"")
            with self.assertRaises(ValueError):
                upd.apply_downloaded_update(self.root/"update.exe",portable,1,portable/"app.exe")
            launch.assert_not_called()
            upd.apply_downloaded_update(self.root/"update.exe",installed,1,installed/"app.exe")
            self.assertIn("/DIR="+str(installed.resolve()),launch.call_args.args[0])
            (installed/"unins000.dat").unlink()
            self.assertFalse(upd.is_installed_copy(installed))

    def test_existing_config_survives_updates_and_invalid_json_not_overwritten(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        config = self.root/"config.json"
        app.var_close_to_tray = Mock()
        app.var_close_to_tray.get.return_value = True
        app._hidden_account_ids = {"hidden"}
        app._account_priority_order = ["first"]
        app._prompt_presets = []
        app._get_editor_text = Mock(return_value="draft")
        cfg = core.RunConfig(prompt_queue=[core.QueueItem(text="test",project="A").to_dict()])
        with patch.object(client,"CONFIG_PATH",config):
            config.write_text('{"future_setting":42}')
            self.assertTrue(app._save_config(cfg))
            actual = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(actual["future_setting"],42)
            self.assertEqual(actual["prompt_queue"],cfg.prompt_queue)
            self.assertEqual(actual["hidden_account_ids"],["hidden"])
            config.write_text("{")
            self.assertFalse(app._save_config(cfg))
            self.assertEqual(config.read_text(),"{")

    def test_startup_update_visible_and_respects_setting(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        app.var_auto_check_update = Mock()
        app._open_update_dialog = Mock()
        app.var_auto_check_update.get.return_value = False
        app._show_startup_update()
        app._open_update_dialog.assert_not_called()
        app.var_auto_check_update.get.return_value = True
        app._show_startup_update()
        app._open_update_dialog.assert_called_once_with(startup=True)

    def test_update_dialog_is_singleton(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        app._update_dialog = Mock()
        app._updating = False
        app._create_dialog = Mock()
        app._open_update_dialog(startup=True)
        app._update_dialog.lift.assert_called_once()
        app._create_dialog.assert_not_called()

    def test_reject_domains_and_redirects(self):
        for url in ("http://github.com/x","https://github.com.attacker.invalid/file","https://github.com@evil.invalid/",
                    "https://github.com:8443/test","https://user@github.com/file","https://evil.invalid/"):
            with self.assertRaises(ValueError):
                upd.download_update_asset(url, self.root / "f")
            with self.assertRaises(ValueError):
                upd._TrustedRedirects(upd.ASSET_HOSTS).redirect_request(None,None,302,"",{},url)
        for host in upd.ASSET_HOSTS:
            upd.validate_url("https://" + host + "/file")

    def test_normalization(self):
        self.assertEqual(upd.normalize_github_repo("https://github.com/a/b.git"),"a/b")
        self.assertEqual(upd.normalize_github_repo("../b"),"")
        self.assertGreater(upd.parse_semver("v2.0.1"),upd.parse_semver("2.0.0"))
        self.assertEqual(upd.select_best_release_asset([dict(name="../Setup.exe",browser_download_url="https://github.com/f")])[0],"")

    def test_zip_slip(self):
        for bad in ["../escape", r"a\..\escape","/root","C:/escape","//server/share", "file:stream","con.txt","name. /x","link"]:
            archive = self.root / "test.zip"
            with zipfile.ZipFile(archive,"w") as z:
                z.writestr("good",b"ok")
                m = zipfile.ZipInfo(bad)
                if bad == "link":
                    m.external_attr = 0o120777 << 16
                z.writestr(m,b"bad")
            with self.assertRaises(ValueError):
                upd.extract_update_zip(archive,self.root / "stage")
            self.assertFalse((self.root / "stage").exists())

    def test_truncated_download(self):
        resp = Mock(headers={"Content-Length":"10"})
        resp.read.side_effect = [b"short",b""]
        with patch.object(upd, "_open") as op:
            op.return_value.__enter__.return_value = resp
            with self.assertRaises(ValueError):
                upd.download_update_asset("https://github.com/file",self.root / "f")
        self.assertFalse(list(self.root.iterdir()))

    def test_cancel_before_update(self):
        app = client.CodexClientApp.__new__(client.CodexClientApp)
        app._updating = app.is_busy_op = False
        app.is_running = True
        app._stop_task = Mock()
        with patch.object(client.messagebox,"askyesno",side_effect=[False,True]):
            self.assertFalse(app._confirm_update(None))
            app._stop_task.assert_not_called()
            self.assertTrue(app._confirm_update(None))
            app._stop_task.assert_called_once()
            self.assertFalse(app._confirm_update(None))

    def test_powershell_update_with_quoted_paths(self):
        stage = self.root / "中 文' [stage]"
        dest = self.root / "安装 目录' [demo]"
        stage.mkdir()
        dest.mkdir()
        archive = self.root / "test.zip"
        for name in upd.PRESERVE_USER_FILES:
            (dest / name).write_bytes(b"preserve")
        with zipfile.ZipFile(archive, "w") as z:
            for name in upd.PRESERVE_USER_FILES:
                z.writestr("app/"+name,b"bad")
            z.writestr("app/sub/test.txt",b"ok")
            z.writestr("app/probe ' x.py","import json,sys,pathlib\npathlib.Path('result.json').write_text(json.dumps(sys.argv[1:]))")
        src = upd.extract_update_zip(archive, stage / "payload")
        args = [str(dest / "probe ' x.py"),'空 格',"""a'b"c""","", "x y\\", "$test;&"]
        script = upd._write_update_script(stage,src,dest,2147483646,Path(sys.executable),args)
        proc = subprocess.run(["powershell.exe","-NoProfile","-WindowStyle","Hidden","-ExecutionPolicy","Bypass","-File",str(script)],
                              capture_output=True,timeout=25,creationflags=upd.CREATE_NO_WINDOW)
        self.assertEqual(proc.returncode,0,proc.stderr.decode(errors="replace"))
        result = dest / "result.json"
        for _ in range(100):
            if result.exists() and result.stat().st_size:
                break
            time.sleep(.05)
        self.assertEqual(json.loads(result.read_text()),args[1:])
        self.assertEqual((dest / "sub/test.txt").read_bytes(),b"ok")
        for name in upd.PRESERVE_USER_FILES:
            self.assertEqual((dest / name).read_bytes(),b"preserve")
        self.assertFalse((dest / "_apply_update.ps1").exists())


if __name__ == "__main__":
    unittest.main()
