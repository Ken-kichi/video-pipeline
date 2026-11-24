"""ローカルで起動しているVOICEVOX ENGINEのHTTP APIを使って音声合成する。

VOICEVOX(https://voicevox.hiroshiba.jp/)のデスクトップアプリを起動しておくと、
実体はHTTPサーバとして動作し(デフォルト http://127.0.0.1:50021)、
以下の2段階でテキストからWAV音声を生成できる:
  1. POST /audio_query?text=...&speaker=<id>  -> 音声合成用クエリ(JSON)を作成
  2. POST /synthesis?speaker=<id>              -> クエリを渡してWAV音声を合成

このモジュールはVOICEVOX ENGINEが別途起動していることを前提とする。
Claude/GeminiのAPIキーとは無関係の、完全にローカルな話者エンジンとの通信。
"""

import json
import re
from pathlib import Path

import requests

DEFAULT_BASE_URL = "http://127.0.0.1:50021"
DEFAULT_STYLE_NAME = "ノーマル"

# voicevox_script.txtで使われるキャラクター名。
# "[つむぎ] セリフ" のように角括弧付きの場合と、"つむぎ セリフ" のように
# 角括弧なしの場合(過去にLLM抽出で出力されていた)の両方を、パーサーは受け付ける。
KNOWN_SPEAKER_NAMES = ["つむぎ", "ずんだもん"]


def list_speakers(base_url: str = DEFAULT_BASE_URL) -> list[dict]:
    """起動中のVOICEVOX ENGINEから利用可能な話者一覧を取得する。"""
    response = requests.get(f"{base_url}/speakers", timeout=10)
    response.raise_for_status()
    return response.json()


def resolve_speaker_id(
    speakers: list[dict], character_name: str, style_name: str = DEFAULT_STYLE_NAME
) -> int:
    """話者名(例: "ずんだもん")とスタイル名(例: "ノーマル")からspeaker_idを引く。

    VOICEVOXに登録されている名前は「春日部つむぎ」のようにフルネームだが、
    台本上は「つむぎ」のように短縮した名前で呼んでいる場合があるため、
    完全一致が無ければ部分一致（どちらかがどちらかを含む）でも探す。
    指定したスタイルが見つからない場合は、その話者の最初のスタイルにフォールバックする。
    """
    matched_speaker = None
    for speaker in speakers:
        if speaker.get("name") == character_name:
            matched_speaker = speaker
            break

    if matched_speaker is None:
        for speaker in speakers:
            name = speaker.get("name", "")
            if character_name in name or name in character_name:
                matched_speaker = speaker
                break

    if matched_speaker is None:
        available = ", ".join(s.get("name", "?") for s in speakers)
        raise ValueError(
            f"話者「{character_name}」が見つかりません。"
            f"VOICEVOXに登録されている話者: {available}"
        )

    styles = matched_speaker.get("styles", [])
    for style in styles:
        if style.get("name") == style_name:
            return style["id"]
    if styles:
        return styles[0]["id"]
    raise ValueError(
        f"話者「{matched_speaker.get('name')}」にスタイルが登録されていません"
    )


# 字幕には残したいが読み上げには不要な、非言語的な表現。カッコの中に
# これらの語だけが入っている場合に取り除く(例: 「（笑）」がそのまま
# 音声合成され「わらい」と読まれてしまう不具合の対策)。
_NON_VERBAL_PATTERN = re.compile(r"[（(](笑|苦笑|汗|涙|驚き|ため息)[）)]")

# 読み間違いが分かっている単語の読み補正。キーは元のテキスト、値は読み上げ用に
# 差し替えるかな表記。字幕には影響しない(音声合成に渡す直前だけ差し替える)。
# 例: 「空の箱」の「空」がデフォルトで「そら」と読まれ「そらの箱」に
# なってしまう不具合の対策(正しくは「からの箱」)。
READING_OVERRIDES: dict[str, str] = {
    # 「架空」を含む単語(架空の等)が、後述の「空の」ルールに先に食われて
    # 壊れないよう、より具体的な(長い)パターンを先に置く。辞書の反復順序が
    # そのまま適用順序になるため、この並び順に意味がある。
    "架空": "かくう",
    "空の": "からの",
    "誤分類": "ごぶんるい",
    # 「値」は単独では「あたい」だが、「数値」「戻り値」「価値」「値段」等の
    # 複合語では読みが変わる(例: 戻り値=もどりち)。単純な文字列置換で
    # 「値」全体を置き換えると複合語を壊すため、単独用法として安全に判断できる
    # 「この値」「その値」のパターンだけに限定して追加している。他の言い回し
    # (例: 「予測値が」)で読み間違いが起きた場合は、その完全なフレーズを
    # ここに追加すること
    "この値": "このあたい",
    "その値": "そのあたい",
    # 「4分の1」が「よんぷんの1」(分=minutes)、「1000件」が「せんげん」、
    # 「回せる分」が「まわせるふん」と読まれる不具合の対策
    "4分の1": "よんぶんのいち",
    "1000件": "せんけん",
    "回せる分": "回せるぶん",
    # モデル名。「o1」が「オーイチ」、文脈によっては「s1」が「セカンドイチ」と
    # 読まれる。長い「o1-preview」を先に置く(短い「o1」に先に食われないように)
    "o1-preview": "オーワンプレビュー",
    # 「・」区切りの列挙は読み飛ばされ、1つの語のように聞こえる
    "o1・o3・s1": "オーワン、オースリー、エスワン",
    "o1": "オーワン",
    "o3": "オースリー",
    "s1": "エスワン",
    # 英単語・固有名詞の読み間違い(Numarray=ニューマレイ、Caffe=カフ、
    # Pythonic=ピソニック、PEP=ピーイーピー、Tachyon=タキョン)
    "Numarray": "ナムアレイ",
    "Caffe": "カフェ",
    "Pythonic": "パイソニック",
    "PEP": "ペップ",
    "Tachyon": "タキオン",
    # 短い略称(uv/ty)は他の語に混ざる恐れがあるため、前後の語ごと指定する。
    # uvが「ウ」、tyが「タイ」と読まれる(正しくはユーブイ/ティーワイ)
    "管理のuv": "管理のユーブイ",
    "チェッカーのty": "チェッカーのティーワイ",
    # 数の範囲の「〜」は読み飛ばされ「に、さんばい」になる
    "2〜3倍": "2から3倍",
    "1〜2年前": "1から2年前",
}


def _prepare_synthesis_text(text: str) -> str:
    """音声合成に渡す直前のテキスト整形(字幕表示用のtextとは別に扱う)。"""
    cleaned = _NON_VERBAL_PATTERN.sub("", text)
    for original, reading in READING_OVERRIDES.items():
        cleaned = cleaned.replace(original, reading)
    return cleaned


def synthesize_with_query(
    text: str, speaker_id: int, base_url: str = DEFAULT_BASE_URL
) -> tuple[bytes, dict]:
    """1行分のテキストをWAV音声(bytes)と、合成に使ったaudio_query(JSON)のペアに変換する。

    textには字幕用の元の表記(「（笑）」や「空の箱」等)がそのまま渡ってきて構わない。
    音声合成にだけ影響する整形(_prepare_synthesis_text)をここで適用する。

    audio_queryにはモーラ(音節)ごとの子音長・母音長が含まれており、
    mouth_open_intervals_from_query()で口パクのタイミング計算にそのまま使える。
    """
    synthesis_text = _prepare_synthesis_text(text)
    query_response = requests.post(
        f"{base_url}/audio_query",
        params={"text": synthesis_text, "speaker": speaker_id},
        timeout=30,
    )
    query_response.raise_for_status()
    query = query_response.json()

    synthesis_response = requests.post(
        f"{base_url}/synthesis",
        params={"speaker": speaker_id},
        headers={"Content-Type": "application/json"},
        data=json.dumps(query),
        timeout=60,
    )
    synthesis_response.raise_for_status()
    return synthesis_response.content, query


def synthesize(text: str, speaker_id: int, base_url: str = DEFAULT_BASE_URL) -> bytes:
    """1行分のテキストをWAV音声(bytes)に変換する。"""
    wav_bytes, _query = synthesize_with_query(text, speaker_id, base_url)
    return wav_bytes


# 子音区間はこの秒数以下なら前後の母音区間と連結し、口を閉じずに繋げる。
# 実測で子音長は概ね0.03〜0.11秒程度なのに対し、読点等の実際の間(pause_mora)は
# 0.3秒前後あるため、この閾値で「単語内の細かい子音」と「本当の間」を区別できる。
DEFAULT_MOUTH_MERGE_GAP_SECONDS = 0.15


def mouth_open_intervals_from_query(
    query: dict, merge_gap_seconds: float = DEFAULT_MOUTH_MERGE_GAP_SECONDS
) -> list[tuple[float, float]]:
    """audio_queryのモーラ長から、口を開けておく区間(音声ファイル先頭からの相対秒)を作る。

    母音を発音している区間だけを素直に「開」とすると、モーラ(音節)ごとに
    数十msで開閉が切り替わってしまい、チラつくだけで自然な口パクに見えない。
    ここでは母音区間をまず求めた上で、子音1つ分程度の短い隙間
    (merge_gap_seconds以下)は連結し、読点等の実際の間だけ口が閉じるようにする。
    """
    raw_intervals: list[tuple[float, float]] = []
    cursor = query.get("prePhonemeLength") or 0.0

    for phrase in query.get("accent_phrases") or []:
        for mora in phrase.get("moras") or []:
            cursor += mora.get("consonant_length") or 0.0
            vowel_length = mora.get("vowel_length") or 0.0
            if vowel_length > 0:
                raw_intervals.append((cursor, cursor + vowel_length))
            cursor += vowel_length
        pause_mora = phrase.get("pause_mora")
        if pause_mora:
            cursor += pause_mora.get("vowel_length") or 0.0

    if not raw_intervals:
        return []

    merged = [raw_intervals[0]]
    for start, end in raw_intervals[1:]:
        last_start, last_end = merged[-1]
        if start - last_end <= merge_gap_seconds:
            merged[-1] = (last_start, end)
        else:
            merged.append((start, end))
    return merged


def parse_voicevox_script(
    text: str, speaker_names: list[str] | None = None
) -> list[tuple[str, str]]:
    """VOICEVOX用テキストを (話者名, セリフ) のリストに分解する。

    "[話者名] セリフ" (角括弧あり) と "話者名 セリフ" (角括弧なし) の
    どちらの形式にも対応する。話者名は既知のキャラクター名のみを対象にする
    (自由な正規表現だと本文中の記号を誤って話者名と誤認するリスクがあるため)。
    """
    speaker_names = speaker_names or KNOWN_SPEAKER_NAMES
    escaped_names = "|".join(re.escape(name) for name in speaker_names)
    pattern = re.compile(rf"^\s*\[?({escaped_names})\]?[:\s]+(.+?)\s*$")

    lines: list[tuple[str, str]] = []
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        match = pattern.match(raw_line)
        if match:
            speaker_name, line_text = match.groups()
            lines.append((speaker_name, line_text))
    return lines


def synthesize_script_file(
    voicevox_text: str,
    output_dir: str | Path,
    style_map: dict[str, str] | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> list[Path]:
    """voicevox_script.txtの内容から、1セリフ=1WAVファイルとして書き出す。

    ファイル名は "001_つむぎ.wav" のように連番+話者名にし、DaVinci Resolveの
    タイムラインに上から順に並べやすくしている。あわせてmanifest.jsonに
    各ファイルと対応するテキストの一覧を書き出す。
    """
    style_map = style_map or {}
    speakers = list_speakers(base_url)
    speaker_id_cache: dict[str, int] = {}

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    lines = parse_voicevox_script(voicevox_text)
    if not lines:
        raise ValueError(
            "voicevox_script.txtからセリフを1行も抽出できませんでした。"
            f"既知の話者名{KNOWN_SPEAKER_NAMES}で始まる行があるか確認してください。"
        )

    paths: list[Path] = []
    manifest: list[dict] = []
    for i, (character_name, line_text) in enumerate(lines, start=1):
        if character_name not in speaker_id_cache:
            style_name = style_map.get(character_name, DEFAULT_STYLE_NAME)
            speaker_id_cache[character_name] = resolve_speaker_id(
                speakers, character_name, style_name
            )
        speaker_id = speaker_id_cache[character_name]

        print(f"  {i:03d}: [{character_name}] {line_text[:30]}...")
        wav_bytes = synthesize(line_text, speaker_id, base_url)

        path = output_dir / f"{i:03d}_{character_name}.wav"
        path.write_bytes(wav_bytes)
        paths.append(path)
        manifest.append(
            {
                "index": i,
                "speaker": character_name,
                "text": line_text,
                "file": path.name,
            }
        )

    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return paths
