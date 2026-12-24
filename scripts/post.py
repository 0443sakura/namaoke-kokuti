#!/usr/bin/env python3
"""下書きを、Instagram と Facebook に投稿します。

  python3 scripts/post.py --draft drafts/2026-09-09.json --dry-run
      1回も投稿せず、何をどこへ出すかだけ表示します。

  python3 scripts/post.py --draft drafts/2026-09-09.json --only story
      ストーリーズだけ投稿します。24時間で消えるので、最初の試しに向いています。

  python3 scripts/post.py --draft drafts/2026-09-09.json
      ぜんぶ投稿します。

  python3 scripts/post.py --draft drafts/2026-09-23.json --on-the-day --only instagram
      当日の朝に出す分です（フィードとストーリー）。「本日◯月◯日！」の画像と「本日は」の本文を使い、
      記録も logs/2026-09-23-today.json と別にします（金曜の分と混ざりません）。

必要な環境変数（GitHub の Secrets に入れます）:
  META_PAGE_TOKEN  長期ページアクセストークン
  META_PAGE_ID     Facebook ページのID
  IG_USER_ID       Instagram のビジネスアカウントID
  META_PLACE_ID    「ミュージックカフェSAKURA」の場所ID（Instagram・Facebook 共通）
"""

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import meta_api  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Instagram は画像をあちらのサーバーが取りに行くため、
# 「取り込み終わったか」を待つ必要があります。
POLL_INTERVAL = 4
POLL_LIMIT = 30  # 4秒 × 30 = 最大2分


class Poster:
    def __init__(self, cfg, draft, env, dry_run=False, on_the_day=False):
        self.cfg = cfg
        self.draft = draft
        self.env = env
        self.dry_run = dry_run
        self.on_the_day = on_the_day   # 当日の朝に出す分
        self.results = []

    # ── 共通の道具 ────────────────────────────────────────────

    def image_urls(self, kind):
        """投稿する画像の公開URLです。

        make_images.py がその週の画像を images/weekly/開催日/ に作っていれば、
        そちらを使います（開催日とホスト名が入っています）。
        当日の朝の分は、さらに images/weekly/開催日/today/ を先に探します
        （見出しが「本日◯月◯日！」になっているものです）。

        無ければ一段ずつ手前に戻ります。作り忘れても投稿は止まりません。
        """
        base = self.cfg["image_base_url"].rstrip("/")
        date = self.draft["開催日"]
        urls = []
        for name in self.cfg["images"][kind]:
            # 探す順番。先にあったものを使います。
            wanted = []
            if self.on_the_day:
                wanted.append(f"weekly/{date}/today/{name}")
            wanted.append(f"weekly/{date}/{name}")

            for rel in wanted:
                if (ROOT / "images" / rel).exists():
                    urls.append(f"{base}/{rel}")
                    break
            else:
                # feed-2.jpg と feed-3.jpg は、もとのままでよいので、ここを通るのがふつうです。
                # ほかの画像がここを通ると「本日！」のままのものが出てしまいます。
                if name not in ("feed-2.jpg", "feed-3.jpg"):  # feed-3 は青いポスター（毎週同じ）
                    self.log(f"  ⚠ images/{wanted[0]} がありません。"
                             "「本日！」と書かれたままの画像が出ます。")
                urls.append(f"{base}/{name}")
        if kind == "feed":
            urls += self.extra_urls()
        return urls

    def extra_urls(self):
        """その回だけフィードの最後に足す画像です（data/extras.json）。"""
        base = self.cfg["image_base_url"].rstrip("/")
        return [f"{base}/weekly/{self.draft['開催日']}/{n}" for n in self.draft.get("追加画像") or []]

    def log(self, msg):
        print(msg, flush=True)

    def record(self, step, ok, detail):
        self.results.append({"step": step, "ok": ok, "detail": detail})
        self.log(f"  {'✅' if ok else '❌'} {step}: {detail}")

    def graph_post(self, path, params):
        if self.dry_run:
            self.log(f"  [下書き確認] POST {path}")
            for k, v in params.items():
                v = str(v)
                # 本文は省略しません。ここを読んで文面を確かめてもらうためです。
                if k not in ("caption", "message") and len(v) > 200:
                    v = v[:200] + " …"
                self.log(f"      {k} = {v}")
            return {"id": f"DRYRUN-{path.replace('/', '-')}"}
        return meta_api.post(path, params, self.env["token"])

    def wait_container(self, container_id):
        """Instagram が画像を取り込み終わるまで待ちます。"""
        if self.dry_run:
            return
        for _ in range(POLL_LIMIT):
            res = meta_api.get(container_id, {"fields": "status_code,status"}, self.env["token"])
            code = res.get("status_code")
            if code == "FINISHED":
                return
            if code == "ERROR":
                raise meta_api.GraphError(
                    container_id, {"error": {"message": res.get("status", "取り込みに失敗しました")}}
                )
            time.sleep(POLL_INTERVAL)
        raise meta_api.GraphError(container_id, {"error": {"message": "取り込みが2分で終わりませんでした"}})

    # ── Instagram ────────────────────────────────────────────

    def instagram_feed(self):
        ig = self.env["ig_user_id"]
        caption = self.draft["captions"]["instagram"]
        if self.on_the_day:
            caption = on_the_day_caption(caption)
        tags = self.draft.get("user_tags") or []

        def build(use_tags):
            children = []
            for url in self.image_urls("feed"):
                params = {"image_url": url, "is_carousel_item": "true"}
                # 足した画像は別の催しのものなので、この回のメンバーのタグは付けません。
                if use_tags and url not in self.extra_urls():
                    params["user_tags"] = json.dumps(use_tags, ensure_ascii=False)
                child = self.graph_post(f"{ig}/media", params)["id"]
                self.wait_container(child)
                children.append(child)

            parent_params = {
                "media_type": "CAROUSEL",
                "children": ",".join(children),
                "caption": caption,
            }
            if self.env.get("place_id"):
                parent_params["location_id"] = self.env["place_id"]
            parent = self.graph_post(f"{ig}/media", parent_params)["id"]
            self.wait_container(parent)
            return self.graph_post(f"{ig}/media_publish", {"creation_id": parent})["id"]

        try:
            post_id = build(tags)
        except meta_api.GraphError as e:
            if not tags:
                raise
            # タグ付けは、相手が非公開だったりタグを許可していないと投稿ごと失敗します。
            # 1人のせいで全員のタグが落ちないよう、1人ずつ試して、通る人だけで出し直します
            # （2026-12-14 にさくらさんから。鷲見さんが非公開でも、森江さん・浅井さんには付けたい）。
            self.log(f"  ⚠ タグ付きで失敗しました（{e.detail}）。1人ずつ確かめます")
            ok_tags = self.taggable(tags)
            dropped = [t["username"] for t in tags if t not in ok_tags]
            if ok_tags and dropped:
                try:
                    post_id = build(ok_tags)
                    self.record(f"Instagram フィード（@{'・@'.join(dropped)} のタグを外して再投稿）",
                                True, post_id)
                    return
                except meta_api.GraphError as e2:
                    self.log(f"  ⚠ それでも失敗しました（{e2.detail}）")
            # 本文の @メンション は残るので、最後はタグ無しで投稿し直します。
            self.log("  ⚠ タグ無しで投稿し直します")
            post_id = build([])
            self.record("Instagram フィード（タグ無しで再投稿）", True, post_id)
            return

        self.record("Instagram フィード", True, post_id)

    def taggable(self, tags):
        """タグを1人ずつ付けて、公開しない入れ物を作ってみます。通った人だけを返します。

        入れ物は media_publish しないので、どこにも出ません（24時間で消えます）。
        """
        ig = self.env["ig_user_id"]
        url = self.image_urls("feed")[0]
        ok = []
        for t in tags:
            try:
                cid = self.graph_post(f"{ig}/media", {
                    "image_url": url, "is_carousel_item": "true",
                    "user_tags": json.dumps([{**t, "x": 0.5}], ensure_ascii=False),
                })["id"]
                self.wait_container(cid)
                ok.append(t)
                self.log(f"    @{t['username']} … タグ付けできます")
            except meta_api.GraphError as e:
                self.log(f"    @{t['username']} … タグ付けできません（{e.detail}）")
        return ok

    def instagram_story(self):
        ig = self.env["ig_user_id"]
        for i, url in enumerate(self.image_urls("story"), 1):
            cid = self.graph_post(f"{ig}/media", {"image_url": url, "media_type": "STORIES"})["id"]
            self.wait_container(cid)
            post_id = self.graph_post(f"{ig}/media_publish", {"creation_id": cid})["id"]
            self.record(f"Instagram ストーリー {i}枚目", True, post_id)

    # ── Facebook ─────────────────────────────────────────────

    def _upload_unpublished(self, url):
        """あとで使うために、公開しない写真としてアップロードします。"""
        return self.graph_post(f"{self.env['page_id']}/photos", {"url": url, "published": "false"})["id"]

    def facebook_feed(self):
        page = self.env["page_id"]
        photo_ids = [self._upload_unpublished(u) for u in self.image_urls("feed")]

        params = {"message": self.draft["captions"]["facebook"]}
        for i, pid in enumerate(photo_ids):
            params[f"attached_media[{i}]"] = json.dumps({"media_fbid": pid})
        if self.env.get("place_id"):
            params["place"] = self.env["place_id"]

        post_id = self.graph_post(f"{page}/feed", params)["id"]
        self.record("Facebook フィード", True, post_id)

    def facebook_story(self):
        page = self.env["page_id"]
        for i, url in enumerate(self.image_urls("story"), 1):
            photo_id = self._upload_unpublished(url)
            res = self.graph_post(f"{page}/photo_stories", {"photo_id": photo_id})
            self.record(f"Facebook ストーリー {i}枚目", True, res.get("post_id") or res.get("id", "投稿しました"))

    # ── 進行 ─────────────────────────────────────────────────

    def run(self, only):
        steps = [
            ("instagram_feed", "Instagram フィード", self.instagram_feed),
            ("instagram_story", "Instagram ストーリー", self.instagram_story),
            ("facebook_feed", "Facebook フィード", self.facebook_feed),
            ("facebook_story", "Facebook ストーリー", self.facebook_story),
        ]
        for key, label, fn in steps:
            if not self.cfg["post_to"].get(key, False):
                self.log(f"— {label}：config.json で off になっています")
                continue
            if only and only not in key:
                continue
            self.log(f"\n— {label}")
            try:
                fn()
            except meta_api.GraphError as e:
                self.record(label, False, e.detail)
        return self.results


def summary(draft, results, dry_run, on_the_day=False, cfg=None, story_urls=None):
    d = dt.date.fromisoformat(draft["開催日"])
    head = "下書き確認（投稿していません）" if dry_run else "投稿結果"
    what = "当日のおしらせ" if on_the_day else "告知"
    lines = [f"### {head} — {d.month}/{d.day}（水）の{what}", ""]
    for r in results:
        lines.append(f"- {'✅' if r['ok'] else '❌'} {r['step']} … {r['detail']}")
    miss = draft["アカウント未登録"]["instagram"]
    if miss:
        lines += ["", f"> ℹ️ アカウント未登録のためタグ付けを飛ばした方：{'、'.join(miss)}"]
    if on_the_day and story_urls:
        lines += facebook_story_kit(cfg, story_urls)
    return "\n".join(lines)


def facebook_story_kit(cfg, story_urls):
    """Facebook のストーリーズに手で上げるための一式です（2026-09-30 から）。

    Facebook は自動で出せないので、当日の朝の Issue のコメントに、
    Instagram と同じ画像2枚と、画像に重ねる短い文字を添えます。
    ストーリーズには本文の欄が無いので、文字は画像の上に重ねる分だけです。
    """
    text1, text2 = facebook_story_texts(cfg)
    lines = ["", "---", "", "### 📱 Facebook のストーリーズ用（手で上げる分）", "",
             "Instagram に出たものと同じ画像です。**1枚目 → 2枚目**の順に上げてください。",
             "スマホなら、下の「画像を開く」を押して、画像を**長押し →「写真に保存」**で入ります。", ""]
    for i, url in enumerate(story_urls, 1):
        lines += [f"**{i}枚目** … [画像を開く]({url})", "", f"<img src=\"{url}\" width=\"240\">", ""]
    lines += ["文字も入れる場合は、「Aa」を押して、これを貼ります（入れなくても伝わります）。", "",
              "1枚目に重ねる文字", "```", text1, "```", "",
              "2枚目に重ねる文字", "```", text2, "```", "",
              "上げる前に、**お店のページ（ミュージックカフェsakura）**になっているか見てください。"]
    return lines


def facebook_story_texts(cfg):
    """Facebook のストーリーズの画像に重ねる短い文字（1枚目・2枚目）です。

    Issue のコメントと、Mac の画面のお知らせ（scripts/mac/fbkit.sh）の両方がこれを使います。
    """
    shop, ev = cfg["shop"], cfg["event"]
    return f"今夜{ev['start']}〜！\n{shop['name']}", f"{shop['address']}\n{shop['tel']}"


def on_the_day_caption(caption):
    """当日の本文です。金曜の本文の「次回は 10/21（水）」を「本日は」にします。

    当日の Instagram のフィードと、Facebook に手で貼る文章（scripts/mac/fbkit.sh）の両方がこれを使います。

    2026-10-21 にさくらさんから指示がありました。金曜の本文（build_draft.py の render()）は変えません。
    """
    return re.sub(r"^次回は", "本日は", caption, count=1, flags=re.M)


def main():
    ap = argparse.ArgumentParser(description="下書きを Instagram と Facebook に投稿します")
    ap.add_argument("--draft", required=True, help="build_draft.py が作った json")
    ap.add_argument("--dry-run", action="store_true", help="投稿せず、内容だけ表示する")
    ap.add_argument("--only", choices=["feed", "story", "instagram", "facebook",
                                       "instagram_feed", "instagram_story",
                                       "facebook_feed", "facebook_story"],
                    help="一部だけ投稿する（story は24時間で消えるので試しに向きます）")
    ap.add_argument("--on-the-day", action="store_true",
                    help="当日の朝に出す分（today/ の画像を使い、記録も別にします）")
    ap.add_argument("--approval", help="承認コメントで本文が差し替えられていたら、そちらを使う")
    args = ap.parse_args()

    cfg = json.loads((ROOT / "data" / "config.json").read_text(encoding="utf-8"))
    draft = json.loads(pathlib.Path(args.draft).read_text(encoding="utf-8"))

    # さくらさんが承認コメントで本文を直していたら、そちらを使います。
    if args.approval and pathlib.Path(args.approval).exists():
        override = json.loads(pathlib.Path(args.approval).read_text(encoding="utf-8")).get("override") or {}
        for platform, text in override.items():
            draft["captions"][platform] = text
            print(f"本文を差し替えました（{platform}）", file=sys.stderr)

    env = {
        "token": os.environ.get("META_PAGE_TOKEN", ""),
        "page_id": os.environ.get("META_PAGE_ID", ""),
        "ig_user_id": os.environ.get("IG_USER_ID", ""),
        "place_id": os.environ.get("META_PLACE_ID", ""),
    }
    if args.dry_run:
        # 表示を読みやすくするための仮の値です。通信はしません。
        env = {k: (v or f"<{k}>") for k, v in env.items()}
    else:
        missing = [k for k in ("token", "page_id", "ig_user_id") if not env[k]]
        if missing:
            raise SystemExit(
                "次の設定が足りません: " + "、".join(missing) +
                "\nセットアップ手順.md の 4 をご覧ください。"
            )
        if not env["place_id"]:
            print("⚠ META_PLACE_ID が空です。位置情報なしで投稿します。", file=sys.stderr)

    if cfg["image_base_url"].startswith("https://raw.githubusercontent.com/YOUR-GITHUB-NAME"):
        msg = "data/config.json の image_base_url が、まだ見本のままです。GitHub の公開URLに書き換えてください。"
        if args.dry_run:
            print(f"⚠ {msg}", file=sys.stderr)
        else:
            raise SystemExit(msg)

    poster = Poster(cfg, draft, env, dry_run=args.dry_run, on_the_day=args.on_the_day)
    results = poster.run(args.only)

    text = summary(draft, results, args.dry_run, args.on_the_day,
                   cfg=cfg, story_urls=poster.image_urls("story") if args.on_the_day else None)
    print("\n" + text)

    if not args.dry_run:
        # 当日の分は別の記録にします。金曜の分と混ざると、
        # already_posted.py が「もう出した」と勘違いします。
        stem = draft["開催日"] + ("-today" if args.on_the_day else "")
        log_path = ROOT / "logs" / f"{stem}.json"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(
            json.dumps({"投稿日時": dt.datetime.now().isoformat(timespec="seconds"),
                        "開催日": draft["開催日"], "結果": results},
                       ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # GitHub Actions から Issue にそのまま貼れるように書き出します
    out = os.environ.get("SUMMARY_FILE")
    if out:
        pathlib.Path(out).write_text(text + "\n", encoding="utf-8")

    if any(not r["ok"] for r in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
