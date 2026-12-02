#!/usr/bin/env python3
"""自测: 正常取用、撤回级联失效、撤回后迟到的上传被拒、并发下无关键查询不受阻。

用法: python3 selftest.py [BASE_URL]   默认 http://127.0.0.1:8000
只依赖标准库。注意: 针对全新空库运行(编号断言基于单调递增)。
"""
import base64
import json
import sys
import threading
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILED = []


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def b64(s):
    return base64.b64encode(s.encode()).decode()


def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), "-", name, extra)
    if not cond:
        FAILED.append(name)


def upload(key, content, deps):
    return call("POST", "/artifacts",
                {"cache_key": key, "content_b64": b64(content), "dependencies": deps})


def get(key):
    return call("GET", "/cache/" + key)


def suite(sdk_key, component_keys):
    return call("POST", "/cache/suite",
                {"sdk_key": sdk_key, "component_keys": component_keys})


def decoded(entry):
    return base64.b64decode(entry["content_b64"]).decode()


def main():
    # ---- 正常取用 ----
    st, sdk = upload("sdk", "sdk-v1", [])
    check("上传 sdk", st == 201 and sdk["id"] > 0, f"-> {st} {sdk}")
    sdk_id = sdk["id"]

    st, app = upload("app", "app-v1", [sdk_id])
    check("上传 app 依赖 sdk", st == 201, f"-> {st} {app}")
    app_id = app["id"]

    st, tests = upload("tests", "tests-v1", [app_id])
    check("上传 tests 间接依赖 sdk", st == 201, f"-> {st} {tests}")
    tests_id = tests["id"]

    st, r = get("sdk")
    got = base64.b64decode(r.get("content_b64", "")).decode() if r.get("hit") else ""
    check("取 sdk 命中且内容一致", st == 200 and r.get("hit") and got == "sdk-v1",
          f"-> {r}")

    st, r = get("no-such-key")
    check("取不存在的键未命中", st == 200 and r.get("hit") is False, f"-> {r}")

    # 同键更新: 返回最新可用制品
    st, sdk2 = upload("sdk", "sdk-v2", [])
    sdk2_id = sdk2["id"]
    st, r = get("sdk")
    check("同键再传后取到最新", r.get("artifact_id") == sdk2_id, f"-> {r}")

    # ---- 撤回: 级联失效 ----
    st, r = call("POST", f"/artifacts/{sdk_id}/revoke")
    check("撤回 sdk-v1", st == 200 and r.get("invalidated") >= 3, f"-> {r}")

    st, r = get("sdk")
    check("撤回后 sdk 键仍命中 sdk-v2(未受影响)", r.get("artifact_id") == sdk2_id, f"-> {r}")
    st, r = get("app")
    check("直接依赖被撤制品的 app 未命中", r.get("hit") is False, f"-> {r}")
    st, r = get("tests")
    check("间接依赖的 tests 未命中", r.get("hit") is False, f"-> {r}")

    # ---- 撤回后迟到的上传 ----
    st, r = upload("late", "stale", [sdk_id])
    inv = r.get("detail", {}).get("invalid_dependencies", [])
    check("迟到上传引用已撤制品被拒 409 并指出失效编号",
          st == 409 and inv == [sdk_id], f"-> {st} {r}")

    st, r = upload("late2", "stale", [app_id])
    inv = r.get("detail", {}).get("invalid_dependencies", [])
    check("引用被级联失效的制品同样被拒", st == 409 and inv == [app_id], f"-> {st} {r}")

    st, r = upload("late3", "stale", [10**9])
    unk = r.get("detail", {}).get("unknown_dependencies", [])
    check("引用不存在的编号被拒并指出", st == 409 and unk == [10**9], f"-> {st} {r}")

    # 合法上传在撤回后仍可进行
    st, app2 = upload("app", "app-v2", [sdk2_id])
    check("撤回后用有效依赖重新上传成功", st == 201, f"-> {st} {app2}")
    st, r = get("app")
    check("app 键恢复命中", r.get("artifact_id") == app2["id"], f"-> {r}")

    # ---- 并发: 撤回期间无关键查询照常完成, 上传与撤回并发不出错 ----
    st, base_art = upload("conc-base", "b", [])
    base_id = base_art["id"]
    dep_ids = []
    for i in range(10):
        st, a = upload(f"conc-{i}", f"c{i}", [base_id])
        dep_ids.append(a["id"])
    st, keep = upload("keep", "k", [])
    keep_id = keep["id"]
    upload("keep-user", "ku", [keep_id])

    errors, results = [], {"get_ok": 0, "upload_ok": 0, "revoke_ok": 0}

    def reader():
        try:
            for _ in range(30):
                st, r = get("keep")
                if st != 200 or not r.get("hit"):
                    errors.append(f"reader got {st} {r}")
                    return
                results["get_ok"] += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"reader exc {e!r}")

    def uploader():
        try:
            for i in range(10):
                st, _ = upload("keep-user", f"ku-{i}", [keep_id])
                if st != 201:
                    errors.append(f"uploader got {st}")
                    return
                results["upload_ok"] += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"uploader exc {e!r}")

    def revoker():
        try:
            st, r = call("POST", f"/artifacts/{base_id}/revoke")
            if st != 200:
                errors.append(f"revoker got {st}")
                return
            results["revoke_ok"] += 1
        except Exception as e:  # noqa: BLE001
            errors.append(f"revoker exc {e!r}")

    threads = ([threading.Thread(target=reader) for _ in range(4)]
               + [threading.Thread(target=uploader) for _ in range(2)]
               + [threading.Thread(target=revoker)])
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check("并发期间无 5xx/异常", not errors, f"-> {errors[:3]}")
    check("撤回期间无关键查询全部完成", results["get_ok"] == 120, f"-> {results}")
    check("并发上传全部成功", results["upload_ok"] == 20, f"-> {results}")
    check("并发撤回成功", results["revoke_ok"] == 1, f"-> {results}")

    st, r = get("conc-3")
    check("并发撤回后依赖制品未命中", r.get("hit") is False, f"-> {r}")
    st, r = get("keep")
    check("无关键仍命中", r.get("hit") is True, f"-> {r}")

    # ---- 成套取用 ----
    st, s1 = upload("suite-sdk", "sdk-A", [])
    s1_id = s1["id"]
    st, c1 = upload("suite-comp-a", "comp-a@sdkA", [s1_id])
    c1_id = c1["id"]
    st, d1 = upload("suite-comp-b", "comp-b@sdkA", [c1_id])  # 间接依赖 SDK
    d1_id = d1["id"]

    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    ok = (st == 200 and r.get("hit") is True
          and r["sdk_artifact_id"] == s1_id
          and r["sdk"]["artifact_id"] == s1_id and decoded(r["sdk"]) == "sdk-A"
          and r["components"]["suite-comp-a"]["artifact_id"] == c1_id
          and decoded(r["components"]["suite-comp-a"]) == "comp-a@sdkA"
          and r["components"]["suite-comp-b"]["artifact_id"] == d1_id
          and decoded(r["components"]["suite-comp-b"]) == "comp-b@sdkA")
    check("成套命中: SDK 与各组件编号和内容一致", ok, f"-> {r}")

    st, r = suite("suite-sdk", ["suite-comp-a", "suite-missing"])
    check("缺少一个组件时整组未命中(无部分结果)",
          st == 200 and r.get("hit") is False and "components" not in r, f"-> {r}")

    # 第二代 SDK: A 已迁移, B 仍属第一代; 新套还缺 B -> 仍选能凑齐的第一代
    st, s2 = upload("suite-sdk", "sdk-B", [])
    s2_id = s2["id"]
    st, c2 = upload("suite-comp-a", "comp-a@sdkB", [s2_id])
    c2_id = c2["id"]
    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    ok = (r.get("hit") is True and r["sdk_artifact_id"] == s1_id
          and r["components"]["suite-comp-a"]["artifact_id"] == c1_id
          and r["components"]["suite-comp-b"]["artifact_id"] == d1_id)
    check("新 SDK 套还缺组件时仍选能凑齐的旧套, 不混用两代",
          ok, f"-> {r}")

    # 补齐第二代的 B 后, 每个组件都取该套中编号最大的制品
    st, d2 = upload("suite-comp-b", "comp-b@sdkB", [c2_id])
    d2_id = d2["id"]
    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    ok = (r.get("hit") is True and r["sdk_artifact_id"] == s2_id
          and r["components"]["suite-comp-a"]["artifact_id"] == c2_id
          and r["components"]["suite-comp-b"]["artifact_id"] == d2_id)
    check("选编号最大的可凑齐 SDK, 组件取该套中编号最大者", ok, f"-> {r}")

    # 真正的分散: 全新组件键 D 只存在于第一代, 而这里只请求 C/D,
    # C 只有第二代制品 -> 两代各缺一个, 整组未命中
    st, cc = upload("suite-comp-c", "comp-c@sdkB", [s2_id])
    st, dd = upload("suite-comp-d", "comp-d@sdkA", [s1_id])
    st, r = suite("suite-sdk", ["suite-comp-c", "suite-comp-d"])
    check("组件分散在两代 SDK 时整组未命中", r.get("hit") is False, f"-> {r}")

    # 同键更新: 新一代组件不含 SDK, 不参与该 SDK 的套; 旧套成员仍有效
    st, d3 = upload("suite-comp-b", "comp-b-fresh", [])
    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    check("同键更新的孤儿组件不冒充该套成员, 仍可回退到旧套成员",
          r.get("hit") is True and r["sdk_artifact_id"] == s2_id
          and r["components"]["suite-comp-b"]["artifact_id"] == d2_id, f"-> {r}")

    # 一个组件用了两个 SDK 制品 -> 该制品不可用于任一单一 SDK 的套
    st, s3 = upload("suite-sdk", "sdk-C", [])
    s3_id = s3["id"]
    st, mix = upload("suite-comp-e", "comp-e-mixed", [s3_id, s1_id])
    mix_id = mix["id"]
    st, r = suite("suite-sdk", ["suite-comp-e"])
    check("组件用了两个 SDK 制品时整组未命中", r.get("hit") is False, f"-> {r}")

    # 撤回最新一代 SDK: 其闭包内组件失效, 应回退到上一代仍能凑齐的套
    st, r = call("POST", f"/artifacts/{mix_id}/revoke")
    st, r = call("POST", f"/artifacts/{s2_id}/revoke")
    check("撤回 sdk-B", st == 200 and r.get("invalidated") >= 3, f"-> {r}")
    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    ok = (r.get("hit") is True and r["sdk_artifact_id"] == s1_id
          and r["components"]["suite-comp-a"]["artifact_id"] == c1_id
          and r["components"]["suite-comp-b"]["artifact_id"] == d1_id)
    check("撤回后重新选套: 回退到仍能凑齐的第一代", ok, f"-> {r}")

    st, r = call("POST", f"/artifacts/{s1_id}/revoke")
    st, r = suite("suite-sdk", ["suite-comp-a", "suite-comp-b"])
    check("全部 SDK 被撤后整组未命中", r.get("hit") is False, f"-> {r}")

    st, r = call("POST", "/cache/suite", {"sdk_key": "x", "component_keys": []})
    check("组件列表为空时 422", st == 422, f"-> {st}")

    # ---- 并发: 成套查询与上传/撤回并发, 返回的整套必须自洽 ----
    live_sdk = "live-sdk"
    live_keys = ["live-comp-a", "live-comp-b"]
    consistency_errors = []

    def publish(gen):
        st, s = upload(live_sdk, f"sdk-g{gen}", [])
        st, a = upload(live_keys[0], f"a-on-g{gen}", [s["id"]])
        upload(live_keys[1], f"b-on-g{gen}", [a["id"]])
        return s["id"]

    def reader():
        try:
            for _ in range(40):
                st, r = suite(live_sdk, live_keys)
                if st != 200:
                    consistency_errors.append(f"suite got {st}")
                    return
                if not r.get("hit"):
                    continue
                tag = decoded(r["sdk"])
                a_tag = decoded(r["components"][live_keys[0]])
                b_tag = decoded(r["components"][live_keys[1]])
                # 三个制品必须来自同一代 SDK, 且 SDK 编号与组件追溯一致
                if not (tag.startswith("sdk-")
                        and a_tag == "a-on-" + tag[4:]
                        and b_tag == "b-on-" + tag[4:]):
                    consistency_errors.append(f"mixed suite {tag} {a_tag} {b_tag}")
                    return
        except Exception as e:  # noqa: BLE001
            consistency_errors.append(f"reader exc {e!r}")

    def churn():
        try:
            stale = []
            for gen in range(6):
                stale.append(publish(gen))
                if gen >= 2:  # 保留最新一代, 撤回更早的
                    st, _ = call("POST", f"/artifacts/{stale.pop(0)}/revoke")
                    if st != 200:
                        consistency_errors.append(f"revoke got {st}")
                        return
        except Exception as e:  # noqa: BLE001
            consistency_errors.append(f"churn exc {e!r}")

    readers = [threading.Thread(target=reader) for _ in range(4)]
    writer = threading.Thread(target=churn)
    for t in readers + [writer]:
        t.start()
    for t in readers + [writer]:
        t.join()
    check("成套查询与上传/撤回并发无异常、整套自洽",
          not consistency_errors, f"-> {consistency_errors[:3]}")

    print()
    if FAILED:
        print(f"{len(FAILED)} 项失败: {FAILED}")
        sys.exit(1)
    print("全部自测通过")


if __name__ == "__main__":
    main()
