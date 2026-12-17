#!/usr/bin/env python3
"""
飞书消息卡片发送脚本

用法:
    python3 feishu_send_card.py --chat-id oc_xxx --title "标题" --content "markdown内容"
    python3 feishu_send_card.py --chat-id oc_xxx --title "标题" --file /path/to/content.md
    python3 feishu_send_card.py --chat-id oc_xxx --card-json '{"type":"template",...}'
    # 发私聊：接收方 id 传 open_id，并显式指定类型
    python3 feishu_send_card.py --chat-id ou_xxx --receive-id-type open_id \
        --title "标题" --subtitle "窗口与口径" --file /path/to/content.md

卡片模板:
    Market Digest 使用预定义模板，自动将 markdown 转成分段卡片
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

_REPO_SCRIPT_DIR_SUFFIX = ("scripts", "dalton", "data_assets", "scripts")


def _resolve_render_card_path() -> Path:
    here = Path(__file__).resolve()
    if here.parent.parts[-4:] == _REPO_SCRIPT_DIR_SUFFIX:
        candidate = (
            here.parents[4]
            / "plugins"
            / "dalton"
            / "skills"
            / "dalton-conventions"
            / "scripts"
            / "render_card.py"
        )
    else:
        candidate = here.with_name("render_card.py")
    if not candidate.is_file() or candidate.is_symlink():
        raise FileNotFoundError(f"shared card renderer not found: {candidate}")
    return candidate


def _load_render_card_module() -> Any:
    path = _resolve_render_card_path()
    mod_name = "_dalton_feishu_render_card"
    cached = sys.modules.get(mod_name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load shared card renderer: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return module


_render_card = _load_render_card_module()
globals().update({name: getattr(_render_card, name) for name in _render_card.__all__})


def get_tenant_token() -> str:
    """从 openclaw.json 读取飞书配置并获取 tenant_access_token"""
    config_path = os.path.expanduser("~/.openclaw/openclaw.json")

    with open(config_path, "r") as f:
        content = f.read()

    # 尝试直接解析 JSON
    try:
        config = json.loads(content)
    except json.JSONDecodeError:
        # 如果失败，尝试清理 JSON5 特性
        # 移除单行注释
        content = re.sub(r"//.*$", "", content, flags=re.MULTILINE)
        # 移除尾随逗号
        content = re.sub(r",\s*([}\]])", r"\1", content)
        config = json.loads(content)
    feishu = config.get("channels", {}).get("feishu", {})

    app_id = feishu.get("appId")
    app_secret = feishu.get("appSecret")

    # 支持 accounts.default 结构
    if not app_id and "accounts" in feishu:
        default_acc = feishu.get("accounts", {}).get("default", {})
        app_id = default_acc.get("appId")
        app_secret = default_acc.get("appSecret")

    if not app_id or not app_secret:
        raise ValueError("Missing feishu appId or appSecret in config")

    # 获取 tenant_access_token
    url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
    data = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode()
    req = urllib.request.Request(url, data, headers={"Content-Type": "application/json"})

    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read())

    if result.get("code") != 0:
        raise ValueError(f"Failed to get token: {result}")

    return result["tenant_access_token"]


def upload_image(path: str, token: str) -> str:
    """上传本地图片到飞书, 返回 img_key (需要应用有 im:resource 权限)."""
    import uuid

    with open(path, "rb") as f:
        data = f.read()
    fname = os.path.basename(path)
    boundary = uuid.uuid4().hex
    parts = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="image_type"'
            f"\r\n\r\nmessage\r\n"
        ).encode(),
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; '
            f'filename="{fname}"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
        + data
        + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://open.feishu.cn/open-apis/im/v1/images",
        body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {token}",
        },
    )
    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read())
    if result.get("code") != 0:
        raise ValueError(f"Image upload failed for {path}: {result}")
    return result["data"]["image_key"]


def resolve_image_placeholders(card: dict[str, Any], token: str) -> None:
    """把 __img__ 占位元素上传并替换为飞书 img 元素，递归支持 Card 2.0 及折叠面板."""

    def _resolve_list(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
        resolved = []
        for el in elements:
            if el.get("tag") == "__img__":
                img_key = upload_image(el["path"], token)
                resolved.append(
                    {
                        "tag": "img",
                        "img_key": img_key,
                        "alt": {"tag": "plain_text", "content": ""},
                        "mode": "fit_horizontal",
                        "preview": True,
                    }
                )
            elif el.get("tag") == "collapsible_panel" and "elements" in el:
                el["elements"] = _resolve_list(el["elements"])
                resolved.append(el)
            else:
                resolved.append(el)
        return resolved

    if "body" in card and isinstance(card["body"], dict) and "elements" in card["body"]:
        card["body"]["elements"] = _resolve_list(card["body"]["elements"])
    if "elements" in card and isinstance(card["elements"], list):
        card["elements"] = _resolve_list(card["elements"])


RECEIVE_ID_TYPES = ["chat_id", "open_id", "user_id", "union_id", "email"]


def send_card(
    chat_id: str,
    card: dict[str, Any],
    token: str,
    receive_id_type: str = "chat_id",
) -> dict[str, Any]:
    """发送消息卡片。receive_id_type 决定 receive_id 是群还是个人。"""
    url = (
        "https://open.feishu.cn/open-apis/im/v1/messages"
        f"?receive_id_type={receive_id_type}"
    )

    payload = {
        "receive_id": chat_id,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
    }

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {token}",
        },
    )

    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def _mirror_to_discord(chat_id, receive_id_type, card, label):
    """发到 Eve tracking 群成功后同步一份到 Discord；失败只报 stderr，不影响飞书结果。"""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from eve_tracking_mirror import mirror_after_feishu
    except Exception as exc:  # noqa: BLE001
        print(
            f"[eve-tracking-mirror] 未加载，Discord 未同步（飞书已发送成功，不要重发飞书）：{exc}",
            file=sys.stderr,
        )
        return None
    return mirror_after_feishu(chat_id, receive_id_type, card, label)


# DALTON-OVERLAY(oc1): Stage card JSON to tmpfs outbox and copy binary images to run_dir when DALTON_NO_DIRECT_SEND == "1".
_ALLOWED_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"})


def _dalton_stage_card_to_outbox(card: dict[str, Any], chat_id: str) -> dict[str, Any]:
    workspace_dir = (
        os.environ.get("OPENCLAW_WORKSPACE")
        or os.environ.get("WORKDIR")
        or os.getcwd()
    )
    run_dir_env = os.environ.get("DALTON_RUN_DIR", "").strip()
    run_id_env = os.environ.get("DALTON_RUN_ID", "").strip()
    outbox_file_env = os.environ.get("DALTON_OUTBOX_FILE", "").strip()

    if run_dir_env:
        run_dir = Path(run_dir_env)
    elif run_id_env:
        run_dir = Path(workspace_dir) / ".dalton-runs" / run_id_env
    else:
        run_dir = Path(workspace_dir) / ".dalton-runs" / "default"

    if outbox_file_env:
        staging_outbox_path = Path(outbox_file_env)
    else:
        staging_outbox_path = (
            Path(tempfile.gettempdir())
            / f"dalton-outbox-{run_id_env or 'default'}"
            / "outbox.json"
        )

    outbox_data: dict[str, Any] = {}
    if staging_outbox_path.is_file():
        try:
            loaded = json.loads(staging_outbox_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                outbox_data = loaded
        except Exception:
            pass

    feishu_cards = outbox_data.get("feishu_cards")
    if not isinstance(feishu_cards, list):
        feishu_cards = []
    card_idx = len(feishu_cards)

    placeholders: list[str] = []

    def _collect_placeholders(elements: list[dict[str, Any]]) -> None:
        for el in elements:
            if not isinstance(el, dict):
                continue
            if el.get("tag") == "__img__" and el.get("path"):
                placeholders.append(str(el["path"]))
            elif el.get("tag") == "collapsible_panel" and isinstance(el.get("elements"), list):
                _collect_placeholders(el["elements"])

    if "body" in card and isinstance(card["body"], dict) and isinstance(card["body"].get("elements"), list):
        _collect_placeholders(card["body"]["elements"])
    if "elements" in card and isinstance(card["elements"], list):
        _collect_placeholders(card["elements"])

    images_entries: list[dict[str, str]] = []
    _script_dir = os.path.dirname(os.path.abspath(__file__))
    if _script_dir not in sys.path:
        sys.path.insert(0, _script_dir)
    from data_tasks_env import get_data_task_config_value

    ocw_prefix = get_data_task_config_value(
        "DALTON_DATA_TASK_LEGACY_WORKSPACE_PREFIX",
        workspace=workspace_dir,
    )
    if ocw_prefix and not ocw_prefix.endswith("/"):
        ocw_prefix += "/"
    for img_idx, placeholder in enumerate(placeholders):
        src_path = Path(placeholder)
        if not src_path.is_file() and not src_path.is_absolute():
            alt = Path(workspace_dir) / placeholder
            if alt.is_file():
                src_path = alt
        if ocw_prefix and not src_path.is_file() and placeholder.startswith(ocw_prefix):
            alt = Path(workspace_dir) / placeholder[len(ocw_prefix) :]
            if alt.is_file():
                src_path = alt

        raw_ext = os.path.splitext(os.path.basename(placeholder))[1].lower()
        safe_ext = raw_ext if raw_ext in _ALLOWED_IMAGE_EXTS else ".png"
        rel_img_path = f"images/card_{card_idx}_img_{img_idx}{safe_ext}"
        dest_img_path = run_dir / rel_img_path
        dest_img_path.parent.mkdir(parents=True, exist_ok=True)
        if src_path.is_file():
            shutil.copy2(src_path, dest_img_path)
        images_entries.append(
            {
                "placeholder": placeholder,
                "path": rel_img_path,
            }
        )

    card_snapshot = copy.deepcopy(card)
    feishu_cards.append(
        {
            "card": card_snapshot,
            "images": images_entries,
            "chat_id": chat_id,
        }
    )
    outbox_data["feishu_cards"] = feishu_cards

    serialized_outbox = json.dumps(outbox_data, ensure_ascii=False, indent=2)
    staging_outbox_path.parent.mkdir(parents=True, exist_ok=True)
    staging_outbox_path.write_text(serialized_outbox, encoding="utf-8")

    return {
        "code": 0,
        "msg": "staged_in_outbox",
        "data": {"message_id": f"dalton_outbox_{card_idx}"},
    }


def main():
    parser = argparse.ArgumentParser(description="发送飞书消息卡片 (Card Schema 2.0)")
    parser.add_argument(
        "--chat-id",
        required=False,
        default="",
        help="接收方 id：群 chat_id（默认），或按 --receive-id-type 传 open_id 等",
    )
    parser.add_argument(
        "--receive-id-type",
        default="chat_id",
        choices=RECEIVE_ID_TYPES,
        help="接收方 id 类型，默认 chat_id；发私聊传 open_id",
    )
    parser.add_argument("--title", help="卡片标题")
    parser.add_argument("--subtitle", help="标题下的小字备注，放窗口与口径这类元信息")
    parser.add_argument("--tag", help="卡片右上角业务标签文案（如：市场晨报、周度 Tracking）")
    parser.add_argument(
        "--tag-color",
        default="",
        help="标签颜色（blue/purple/orange/indigo/wathet/green/grey等）",
    )
    parser.add_argument(
        "--header-template",
        default="indigo",
        help="卡片标题栏配色：indigo(默认)/blue/turquoise/green/orange/red/carmine/violet/purple/grey 等",
    )
    parser.add_argument("--content", help="Markdown 内容（直接传入）")
    parser.add_argument("--file", help="Markdown 内容文件路径")
    parser.add_argument("--card-json", help="完整的卡片 JSON（跳过模板转换）")
    parser.add_argument(
        "--card-json-file",
        help="完整卡片 JSON 的文件路径（跳过模板转换；大卡片别塞进命令行参数）",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印卡片 JSON，不执行发送网络请求"
    )
    parser.add_argument("--json", action="store_true", help="JSON 输出模式")

    args = parser.parse_args()

    try:
        if args.card_json or args.card_json_file:
            # 直接使用传入的卡片 JSON
            if args.card_json_file:
                with open(args.card_json_file, "r", encoding="utf-8") as f:
                    card = json.load(f)
            else:
                card = json.loads(args.card_json)
            cards = _render_card.split_feishu_card_to_chunks(card)
        else:
            # 从 markdown 构建卡片
            if args.file:
                with open(args.file, "r", encoding="utf-8") as f:
                    content = f.read()
            elif args.content:
                content = args.content
            else:
                raise ValueError("Must provide --content, --file, or --card-json")

            title = args.title or "Market Digest"
            cards = _render_card.markdown_to_card_chunks(
                markdown=content,
                title=title,
                subtitle=args.subtitle or "",
                header_template=args.header_template,
                tag=args.tag or "",
                tag_color=args.tag_color or "",
            )

        # 如果是 dry-run 模式，直接打印卡片 JSON 并退出，不请求网络
        if args.dry_run:
            payload = cards[0] if len(cards) == 1 else cards
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return

        if not args.chat_id:
            raise ValueError("--chat-id is required when not running in --dry-run mode")

        # DALTON-OVERLAY(oc1): When running inside Dalton data task runner, stage card and images in run outbox.
        if os.environ.get("DALTON_NO_DIRECT_SEND") == "1":
            results = [_dalton_stage_card_to_outbox(c, args.chat_id) for c in cards]
            result = results[0]
            if args.json:
                output = {
                    "status": "ok",
                    "message_id": result.get("data", {}).get("message_id"),
                    "message_ids": [r.get("data", {}).get("message_id") for r in results],
                    "cards_sent": len(results),
                    "result": result,
                }
                print(json.dumps(output, ensure_ascii=False, indent=2))
            else:
                print(f"✅ 卡片发送成功: {result.get('data', {}).get('message_id')}")
            return

        token = get_tenant_token()
        results: list[dict[str, Any]] = []
        mirrors: list[Any] = []
        for card_chunk in cards:
            mirror_source = json.loads(
                json.dumps(card_chunk)
            )  # 图片占位上传后只剩 img_key，同步要在这之前取
            resolve_image_placeholders(card_chunk, token)
            res = send_card(args.chat_id, card_chunk, token, args.receive_id_type)
            results.append(res)
            if res.get("code") == 0:
                m = _mirror_to_discord(
                    args.chat_id, args.receive_id_type, mirror_source, args.title or ""
                )
                if m is not None:
                    mirrors.append(m)
            else:
                break
        result = results[-1]
        all_ok = len(results) == len(cards) and all(r.get("code") == 0 for r in results)
        mirror = mirrors[-1] if mirrors else None

        if args.json:
            output = {
                "status": "ok" if all_ok else "error",
                "message_id": results[0].get("data", {}).get("message_id") if results else None,
                "message_ids": [
                    r.get("data", {}).get("message_id") for r in results if r.get("code") == 0
                ],
                "cards_sent": len(results),
                "result": result,
            }
            if mirror is not None:
                output["discord_mirror"] = {
                    k: mirror.get(k) for k in ("status", "messages_total", "error")
                }
            print(json.dumps(output, ensure_ascii=False, indent=2))
            if not all_ok:
                sys.exit(1)
        else:
            if all_ok:
                print(f"✅ 卡片发送成功: {results[0].get('data', {}).get('message_id')}")
            else:
                print(f"❌ 发送失败: {result}")
                sys.exit(1)

    except Exception as e:
        if args.json:
            print(json.dumps({"status": "error", "error": str(e)}, ensure_ascii=False))
        else:
            print(f"❌ 错误: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
