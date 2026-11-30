"""script.md・スライド画像・VOICEVOX音声から、字幕付きの完成動画を組み立てる。

ffmpegを外部コマンドとして呼び出す(要インストール。Macなら `brew install ffmpeg-full`)。
話者ごとに字幕の色を変える(つむぎ=黄色系、ずんだもん=緑系)ため、SRTではなく
ASS(Advanced SubStation Alpha)形式の字幕を生成し、ffmpegの`ass`フィルタで
焼き込む。日本語フォントはfontconfig経由の解決に頼らず、同梱の静的Noto Sans JP
(Bold/Regular)を`fontsdir`オプションで直接指定する
(可変フォントだとfontconfigがウェイトを正しく解決できず、文字化けする事例があったため)。

流れ:
  1. script_parser.parse_script()でscript.mdをシーン・セリフに分解
     (voicevox_agentのLLM抽出ではなく、正規表現による決定的パースを使う。
     どのセリフがどのシーン=どのスライドに対応するかを確実にするため)
  2. 各セリフをVOICEVOX ENGINEで直接音声合成し、長さを計測。セリフ間には
     自然な会話に見えるよう無音の"間"(PAUSE_BETWEEN_LINES_SECONDS)を挿入する
     (話者+セリフ内容でキャッシュするため、同じ台本での再実行時は再合成しない)
  3. slides/manifest.jsonのscene_numberから、各スライドの表示時間を計算
     (シーンの開始〜次のシーンの開始までの実時間を使い、セリフ間の"間"も
     取りこぼさないようにする)
  4. セリフごとのタイミングでASS字幕(話者別に色分け)を生成
  5. (任意) assets/characters/に立ち絵の口開閉2状態(closed/open)のPNGが
     揃っていれば、そのキャラクターが喋っている区間だけ口を開いた画像に
     切り替えるオーバーレイをffmpegのoverlay+enableで合成する
     (画像はcharacter_renderer.pyでPSD立ち絵素材から書き出す)
  6. ffmpegで (a)音声を結合 (b)スライド画像を表示時間通りに並べた無音動画を作成
     (c) 動画+音声+字幕(+キャラクター)を1本のmp4に合成

タイミングの一致について(重要):
  音声トラック・字幕・スライド表示時間は、すべて同じ「cursor」の積み上げ
  (各セリフの実測時間 + セリフ間の間)から計算しており、この3つが
  食い違わないようにしている。動画は冒頭のタイトルスライドを挟まず、
  最初のセリフからそのまま始まる。
"""

import hashlib
import json
import subprocess
import wave
from dataclasses import dataclass, field
from pathlib import Path

from video_pipeline import character_emotion_assets
from video_pipeline.script_parser import flatten_lines, parse_script
from video_pipeline.slide_image_builder import extract_shorts_text
from video_pipeline.subtitle_layout import (
    SUBTITLE_FONT_SIZE,
    SUBTITLE_MARGIN_L,
    SUBTITLE_MARGIN_R,
    SUBTITLE_MARGIN_V,
    SUBTITLE_MAX_WIDTH,
    split_subtitle_chunks,
    wrap_subtitle_text,
)
from video_pipeline.voicevox_client import (
    DEFAULT_BASE_URL,
    DEFAULT_STYLE_NAME,
    list_speakers,
    mouth_open_intervals_from_query,
    resolve_speaker_id,
    synthesize_with_query,
)

FONTS_DIR = Path(__file__).parent / "assets" / "fonts"
CHARACTER_ASSETS_DIR = Path(__file__).parent / "assets" / "characters"
PAGE_TURN_SFX_PATH = Path(__file__).parent / "assets" / "sfx" / "page_turn.mp3"

# 話者ごとの字幕色(ASS形式 &HAABBGGRR)。黄色系/緑系。
SUBTITLE_STYLE_COLORS = {
    "つむぎ": "&H0000E5FF",  # 黄色系 (R255,G229,B0)
    "ずんだもん": "&H0055AA55",  # 緑系 (R85,G170,B85)
}
DEFAULT_STYLE_COLOR = "&H00FFFFFF"  # 白(未知の話者向けフォールバック)

# キャラクター立ち絵の画面上の配置(つむぎ=左下、ずんだもん=右下)と
# ファイル名の接頭辞(prepare_characters.pyの出力先と対応させる)。
CHARACTER_PREFIXES = {"つむぎ": "tsumugi", "ずんだもん": "zundamon"}
CHARACTER_POSITIONS = {"つむぎ": "left", "ずんだもん": "right"}
CHARACTER_MARGIN_X = 40
# 動画本編でのキャラクター表示の高さ(px)。prepare_charactersが書き出す
# PNG(デフォルト480px)をこの高さに縮小してオーバーレイする。字幕や
# code/diagramスライドの表示領域と被らないよう、やや小さめにしている
# (実際にキャラクターが字幕・スライド内容と重なる不具合が起きたため)。
CHARACTER_VIDEO_HEIGHT = 300
# 左右反転して合成するキャラクター。つむぎの素材は画面左下に置くと外側(左)を
# 向いて見えるため、反転して右下のずんだもんと向き合わせる。
CHARACTER_MIRRORED = {"つむぎ"}

VIDEO_WIDTH = 1920
VIDEO_HEIGHT = 1080
VIDEO_FPS = 25
# セリフとセリフの間に挿入する無音の長さ(秒)。会話らしい"間"を作るため。
PAUSE_BETWEEN_LINES_SECONDS = 0.4
# 字幕のフォントサイズ・折り返し幅・MarginVはsubtitle_layout.pyに集約している
# (slide_image_builder側の字幕用余白の動的計算と定義をズレさせないため)。
# 対応するスライドが見つからないシーンの最小表示時間(秒)。極端に短い
# 無表示区間を避けるための下限。
MIN_SLIDE_DURATION_SECONDS = 0.5

# 静止画スライドに、ゆっくりとしたズームイン(Ken Burns風)を常時かけるための設定。
# シーン分割・スライド枚数を増やしても、1枚のスライドがその表示時間中
# 完全に無変化(ピクセル単位で1枚も動かない)だと視聴者には「止まっている」
# ように見えてしまう。常にごくわずかにズームさせることで、スライド自体の
# 枚数を増やさなくても「画面が生きている」印象を持たせる。
# ズームが強すぎると文字が読みにくくなる/わざとらしくなるため、控えめな値にする。
#
# ズーム“量”ではなく“速度”を固定にしている点に注意: 表示時間が長いスライド
# (詳細解説パートなど、1シーンのセリフが長くスライド枚数が絞られている箇所)
# で表示終了時点の倍率を固定値にすると、その固定量を長い秒数に薄く引き延ばす
# ことになり、ズームがほぼ体感できないほど遅くなって「静止画になった」ように
# 見える不具合が実際にあった(表示30秒超のスライドでズーム速度が8秒スライドの
# 1/4以下になっていた)。速度を固定することで表示時間によらず同じ体感速度を保ち、
# SLIDE_ZOOM_MAX_SCALEで長時間スライドでもズームしすぎない上限を設ける。
#
# ただし現在はデフォルトで無効にしている。zoompanは切り出し位置を整数ピクセルに
# 丸めるため、この遅いズームではアップスケールしても画面が小刻みに前後し、
# 「スライドががくがく動いて見づらい」状態になる(視聴者コメントを受け、
# フレーム間の移動量を測定して確認した)。
SLIDE_ZOOM_ENABLED = False
SLIDE_ZOOM_RATE_PER_SECOND = 0.006  # 1秒あたりのズーム倍率増加量(0.6%/秒)
SLIDE_ZOOM_MAX_SCALE = 1.15  # 表示時間がどれだけ長くても、これ以上はズームしない
# zoompanフィルタは入力解像度が低いとガタつくため、いったん高解像度に
# アップスケールしてからズーム・最終解像度へダウンスケールする
_ZOOM_UPSCALE_FACTOR = 2

# BGM・ページめくり音は音声(セリフ)より小さくする。0.0〜1.0の相対音量。
BGM_VOLUME = 0.2
PAGE_TURN_VOLUME = 0.5
# BGMの開始・終了にかけるフェードの長さ(秒)。ループ再生している場合でも
# 動画全体の最初と最後にだけかける(ループの継ぎ目ごとにはかけない)。
BGM_FADE_SECONDS = 3.0


@dataclass
class TimedLine:
    speaker: str
    text: str
    scene_number: int
    start: float
    end: float
    audio_path: Path
    # 発話区間内で「口を開けておく」べき絶対時刻(秒)の区間リスト。
    # VOICEVOXのモーラ長から計算する(voicevox_client.mouth_open_intervals_from_query)。
    # 空の場合は呼び出し側でstart〜end全体を開けっぱなしにフォールバックする。
    mouth_open_intervals: list[tuple[float, float]] = field(default_factory=list)
    # script_parser.ScriptLine.emotionをそのまま引き継ぐ("neutral"|"happy"|
    # "surprised"|"sad"|"angry")。立ち絵オーバーレイ(character_emotion_assets.py)
    # が、このセリフの区間だけ対応する表情差分の立ち絵に切り替える。
    emotion: str = "neutral"


def _wav_duration_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.getnframes()
        rate = wf.getframerate()
        return frames / float(rate)


def character_asset_paths() -> dict[str, dict[str, Path]]:
    """assets/characters/に口の開閉2状態(closed/open)が揃っているキャラクターだけ返す。

    PSD素材を用意していないユーザー向けに、片方または両方揃っていなければ
    そのキャラクターのオーバーレイは単純にスキップされる(エラーにはしない)。
    """
    assets: dict[str, dict[str, Path]] = {}
    for speaker, prefix in CHARACTER_PREFIXES.items():
        closed = CHARACTER_ASSETS_DIR / f"{prefix}_closed.png"
        open_ = CHARACTER_ASSETS_DIR / f"{prefix}_open.png"
        if closed.exists() and open_.exists():
            assets[speaker] = {"closed": closed, "open": open_}
    return assets


def _group_non_neutral_emotion_intervals(
    timeline: list[TimedLine], speaker: str
) -> dict[str, dict[str, list[tuple[float, float]]]]:
    """`timeline`(TimedLineのリスト)から、指定話者の非neutral感情ごとに、
    closedオーバーレイに使うセリフ全体の区間リストと、openオーバーレイに
    使う口パク区間リストを集計する。neutralなセリフは対象外(通常の立ち絵が
    ベースレイヤーのまま使われるため、追加のオーバーレイ段は不要)。"""
    grouped: dict[str, dict[str, list[tuple[float, float]]]] = {}
    for item in timeline:
        if item.speaker != speaker or item.emotion == "neutral":
            continue
        bucket = grouped.setdefault(item.emotion, {"closed": [], "open": []})
        bucket["closed"].append((item.start, item.end))
        bucket["open"].extend(item.mouth_open_intervals or [(item.start, item.end)])
    return grouped


def character_filter(speaker: str, height: int) -> str:
    """立ち絵をoverlayする前にかけるffmpegフィルタ(高さ合わせ+必要なら左右反転)。"""
    scale = f"scale=-2:{height}"
    return f"hflip,{scale}" if speaker in CHARACTER_MIRRORED else scale


def build_enable_expr(intervals: list[tuple[float, float]]) -> str:
    """between(t,s,e)の和で、ffmpegのenableオプション用の式を作る。

    区間が1つも無ければ常に偽("0")を返す。

    注意: ffmpegの式パーサはbetween(...)を+で繋いだ項が約100個を超えると
    スタックを使い果たし、フィルタ初期化が"Cannot allocate memory"で失敗する
    (実測: 101項でNG、100項までOK)。区間数が多くなりうる呼び出し元
    (口パクのモーラ単位区間を長尺動画全体に適用する場合など)では、
    この関数を直接使わずMAX_ENABLE_EXPR_TERMS単位に分割してoverlayフィルタを
    複数段チェーンするappend_overlay_stage()を使うこと。
    """
    if not intervals:
        return "0"
    return "+".join(f"between(t,{start:.3f},{end:.3f})" for start, end in intervals)


# ffmpegの式パーサの実測上限(build_enable_expr参照)。安全に収まるよう
# 上限ちょうどではなく少し余裕を持たせた値にする。
MAX_ENABLE_EXPR_TERMS = 90


def build_exclude_enable_expr(exclude: list[tuple[float, float]]) -> str:
    """exclude区間のいずれにも該当しない時間帯を表すenable式を返す。

    表情差分の立ち絵やopen(口を開けた)立ち絵を重ねている間は、その下の
    ベースレイヤー(通常表情のclosed立ち絵)をこの式で非表示にする(でないと
    同じ位置に2枚の立ち絵が同時に描画され、シルエットの僅かなズレ(手や
    髪の位置が数px違う等)から二重に見えてしまう不具合になる。
    姉妹プロジェクト(code-video-toolkit-app)の実機で確認済みの不具合と
    同じ原因のため、同じ対処を移植している)。build_enable_exprと同じ
    理由でチャンク分割し、各チャンクをnot()で否定してから掛け合わせる
    (0/1値の掛け算は論理積として働く)。
    """
    if not exclude:
        return "1"
    chunks = [
        exclude[i : i + MAX_ENABLE_EXPR_TERMS]
        for i in range(0, len(exclude), MAX_ENABLE_EXPR_TERMS)
    ]
    return "*".join(f"not({build_enable_expr(chunk)})" for chunk in chunks)


def subtract_ranges(
    intervals: list[tuple[float, float]], exclude: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """intervalsの各区間から、excludeと重なる部分を取り除く。

    closed(口を閉じた/通常表情の)立ち絵とopen(口を開けた/表情差分の)
    立ち絵は別々に生成された素材でシルエットが厳密には一致しないため、
    「常時表示+上から重ねる」実装のままだと、上のレイヤーが下のレイヤーの
    シルエットを完全に覆いきれない部分(はみ出た手や髪)が同時に描画され
    続けて二重に見えてしまう。表示区間を互いに排他的にすることで、
    シルエットが多少ずれていても同時に2枚が描画されることが無くなる。
    """
    if not exclude:
        return list(intervals)
    sorted_exclude = sorted(exclude)
    result: list[tuple[float, float]] = []
    for start, end in intervals:
        cursor = start
        for ex_start, ex_end in sorted_exclude:
            if ex_end <= cursor or ex_start >= end:
                continue
            if ex_start > cursor:
                result.append((cursor, min(ex_start, end)))
            cursor = max(cursor, ex_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append((cursor, end))
    return result


def append_overlay_stage(
    filter_stages: list[str],
    current_label: str,
    layer_label: str,
    x_expr: str,
    y_expr: str,
    intervals: list[tuple[float, float]],
    stage_label_prefix: str,
) -> str:
    """current_labelにlayer_labelをintervalsの時間帯だけ重ねるoverlay段を追加する。

    区間数がMAX_ENABLE_EXPR_TERMSを超える場合、1つのenable式に収まらず
    ffmpegの式パーサが失敗する(build_enable_expr参照)ため、区間を
    MAX_ENABLE_EXPR_TERMS件ずつに分けて複数のoverlayフィルタにチェーンする。
    各チャンクの区間は互いに重ならないため、順番に適用しても1つの式で
    表現した場合と同じ結果になる。

    注意(重要): チェーンする段が2つ以上になる場合、layer_labelを明示的に
    splitフィルタで複製してから各overlay段に渡す。同じラベルを複数の
    overlayから参照してもffmpegの構文上はエラーにならず暗黙に分岐して
    くれるが、-loop 1で読み込んだ静止画像(キャラクター立ち絵)をソースに
    した場合、実際には2段目以降のoverlayが有効になった時点でキャラクター
    ごと画面から消えてしまう不具合を実機の長尺動画で確認した(単純な
    color合成のテストでは再現せず、実際のPNG+-loop 1構成でのみ再現した)。
    splitで明示的に複製すれば発生しない。

    区間が1つも無ければfilter_stagesに何も追加せず、current_labelを
    そのまま返す(常に偽の式を1段追加するのと同じ結果になるが、
    フィルタ段を1つ節約できる)。
    """
    if not intervals:
        return current_label

    chunks = [
        intervals[i : i + MAX_ENABLE_EXPR_TERMS]
        for i in range(0, len(intervals), MAX_ENABLE_EXPR_TERMS)
    ]

    if len(chunks) > 1:
        source_labels = [f"{stage_label_prefix}src{i}" for i in range(len(chunks))]
        split_outputs = "".join(f"[{label}]" for label in source_labels)
        filter_stages.append(f"[{layer_label}]split={len(chunks)}{split_outputs}")
    else:
        source_labels = [layer_label]

    label = current_label
    for i, chunk in enumerate(chunks):
        enable_expr = build_enable_expr(chunk)
        out_label = f"{stage_label_prefix}{i}"
        filter_stages.append(
            f"[{label}][{source_labels[i]}]overlay=x={x_expr}:y={y_expr}:"
            f"enable='{enable_expr}'[{out_label}]"
        )
        label = out_label
    return label


def _write_silence_wav(
    path: Path, duration_seconds: float, reference_wav_path: Path
) -> Path:
    """reference_wav_pathと同じフォーマット(サンプルレート等)の無音WAVを作る。

    音声結合はffmpegの`-c copy`(再エンコード無し)で行うため、無音クリップも
    実際のVOICEVOX出力と完全に同じフォーマットでなければ結合できない。
    """
    with wave.open(str(reference_wav_path), "rb") as ref:
        params = ref.getparams()

    n_frames = max(0, int(round(duration_seconds * params.framerate)))
    silence_bytes = b"\x00" * (n_frames * params.nchannels * params.sampwidth)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as out:
        out.setparams(params)
        out.writeframes(silence_bytes)
    return path


def _run_ffmpeg(args: list[str]) -> None:
    command = ["ffmpeg", "-y", *args]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(
            "ffmpegの実行に失敗しました。ffmpegがインストールされているか確認してください。\n"
            f"コマンド: {' '.join(command)}\n"
            f"エラー出力:\n{result.stderr[-4000:]}"
        )


def _format_ass_time(seconds: float) -> str:
    """ASSのタイムスタンプ形式(H:MM:SS.cc)に変換する。"""
    centiseconds = max(0, int(round(seconds * 100)))
    hours, remainder = divmod(centiseconds, 360000)
    minutes, remainder = divmod(remainder, 6000)
    secs, cs = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def _quote_ffmpeg_filter_value(value: str) -> str:
    """ffmpegのフィルタグラフ構文でパス等を安全に渡すためシングルクォートで囲む。

    ffmpegのフィルタ引数パーサーは":"を区切り文字として使うため、パスに
    ":"が含まれる場合や、ffmpegのバージョンによって位置引数(filename=を
    省略した書き方)を受け付けない場合に備え、常に明示的なkey=value形式
    かつシングルクォート囲みで渡す(呼び出し側でfilename=/fontsdir=を付ける)。
    """
    escaped = value.replace("'", "'\\''")
    return f"'{escaped}'"


def synthesize_timeline(
    script_text: str,
    work_dir: str | Path,
    style_map: dict[str, str] | None = None,
    base_url: str = DEFAULT_BASE_URL,
    pause_seconds: float = PAUSE_BETWEEN_LINES_SECONDS,
) -> tuple[list[TimedLine], list[Path]]:
    """script.mdの全セリフを音声合成し、開始/終了時刻つきのタイムラインを作る。

    script_parserで決定的にパースしたセリフを、登場順にそのままVOICEVOXへ
    渡す(voicevox_script.txtは経由しない)。これにより字幕テキスト・音声・
    シーン番号が常に一致することを保証する。

    戻り値の2つ目(audio_segments)は、各セリフの実音声・セリフ間の無音を
    全て含んだ「音声結合に使うファイルの並び」。この並びをそのまま結合
    すれば、字幕・スライド表示時間の計算に使うcursorと完全に一致した
    長さの音声トラックになる。
    """
    style_map = style_map or {}
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = work_dir / "_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    scenes = parse_script(script_text)
    if not scenes:
        raise ValueError(
            "台本からシーン・セリフを1つも抽出できませんでした。"
            "script.mdが「### シーン<N>：」見出しと「つむぎ「〜」」形式の"
            "セリフを含んでいるか確認してください。"
        )
    all_lines = flatten_lines(scenes)

    speakers = list_speakers(base_url)
    speaker_id_cache: dict[str, int] = {}

    timeline: list[TimedLine] = []
    audio_segments: list[Path] = []
    reference_audio_path: Path | None = None
    cursor = 0.0

    for i, line in enumerate(all_lines):
        if line.speaker not in speaker_id_cache:
            style_name = style_map.get(line.speaker, DEFAULT_STYLE_NAME)
            speaker_id_cache[line.speaker] = resolve_speaker_id(
                speakers, line.speaker, style_name
            )
        speaker_id = speaker_id_cache[line.speaker]

        index = i + 1
        # 話者+セリフ本文のハッシュでキャッシュする。同じscript.mdに対して
        # render-videoを何度も再実行しても(ffmpeg側の試行錯誤などで)、
        # 内容が変わっていないセリフはVOICEVOXへの再合成をスキップする。
        cache_key = hashlib.sha256(
            f"{speaker_id}:{line.text}".encode("utf-8")
        ).hexdigest()[:16]
        cached_path = cache_dir / f"{cache_key}.wav"
        cached_query_path = cache_dir / f"{cache_key}.json"
        audio_path = work_dir / f"line_{index:04d}.wav"

        if cached_path.exists() and cached_query_path.exists():
            print(
                f"  {index:03d}: [シーン{line.scene_number}/{line.speaker}] {line.text[:30]}... (キャッシュ利用)"
            )
            audio_path.write_bytes(cached_path.read_bytes())
            query = json.loads(cached_query_path.read_text(encoding="utf-8"))
        else:
            print(
                f"  {index:03d}: [シーン{line.scene_number}/{line.speaker}] {line.text[:30]}..."
            )
            wav_bytes, query = synthesize_with_query(line.text, speaker_id, base_url)
            cached_path.write_bytes(wav_bytes)
            cached_query_path.write_text(
                json.dumps(query, ensure_ascii=False), encoding="utf-8"
            )
            audio_path.write_bytes(wav_bytes)

        if reference_audio_path is None:
            reference_audio_path = audio_path

        duration = _wav_duration_seconds(audio_path)
        local_mouth_intervals = mouth_open_intervals_from_query(query)
        mouth_open_intervals = []
        for start, end in local_mouth_intervals:
            # audio_queryのモーラ長合計と実際のwav尺は理論上ほぼ一致するはずだが、
            # エンジン側の丸め等でわずかにズレる可能性があるため両端をクランプし、
            # クランプの結果start>=endになった区間(尺の外側にはみ出た分)は捨てる。
            clamped_start = max(0.0, min(start, duration))
            clamped_end = max(0.0, min(end, duration))
            if clamped_end > clamped_start:
                mouth_open_intervals.append(
                    (cursor + clamped_start, cursor + clamped_end)
                )
        timeline.append(
            TimedLine(
                speaker=line.speaker,
                text=line.text,
                scene_number=line.scene_number,
                start=cursor,
                end=cursor + duration,
                audio_path=audio_path,
                mouth_open_intervals=mouth_open_intervals,
                emotion=line.emotion,
            )
        )
        audio_segments.append(audio_path)
        cursor += duration

        if i < len(all_lines) - 1:
            pause_path = work_dir / f"pause_{index:04d}.wav"
            _write_silence_wav(pause_path, pause_seconds, reference_audio_path)
            audio_segments.append(pause_path)
            cursor += pause_seconds

    return timeline, audio_segments


def _build_ass_subtitle(timeline: list[TimedLine], output_path: str | Path) -> Path:
    """話者ごとに色分けしたASS字幕ファイルを生成する。

    WrapStyle: 2 を指定し、libass自身による自動折り返しを無効化した上で、
    subtitle_layout.wrap_subtitle_text()で計算した明示的な`\\N`だけに従わせる
    (自動折り返しと手動折り返しが競合してレイアウトが乱れるのを防ぐため)。
    """
    style_lines = []
    for speaker, color in SUBTITLE_STYLE_COLORS.items():
        style_lines.append(
            f"Style: {speaker},Noto Sans JP,{SUBTITLE_FONT_SIZE},{color},&H000000FF,&H00000000,&H80000000,"
            f"-1,0,0,0,100,100,0,0,1,3,2,2,{SUBTITLE_MARGIN_L},{SUBTITLE_MARGIN_R},{SUBTITLE_MARGIN_V},1"
        )
    style_lines.append(
        f"Style: Default,Noto Sans JP,{SUBTITLE_FONT_SIZE},{DEFAULT_STYLE_COLOR},&H000000FF,&H00000000,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,3,2,2,{SUBTITLE_MARGIN_L},{SUBTITLE_MARGIN_R},{SUBTITLE_MARGIN_V},1"
    )

    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {VIDEO_WIDTH}\n"
        f"PlayResY: {VIDEO_HEIGHT}\n"
        "WrapStyle: 2\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        + "\n".join(style_lines)
        + "\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )

    events = []
    for item in timeline:
        style_name = (
            item.speaker if item.speaker in SUBTITLE_STYLE_COLORS else "Default"
        )
        # 長いセリフは複数の字幕に分け、文字数に比例して発話区間を割り振る
        # (一度に出す字幕を最大SUBTITLE_MAX_LINES行に抑え、スライドの図表を覆わない)
        chunks = split_subtitle_chunks(item.text)
        total_chars = sum(len(c) for c in chunks) or 1
        cursor = item.start
        for index, chunk in enumerate(chunks):
            if index == len(chunks) - 1:
                chunk_end = item.end
            else:
                chunk_end = cursor + (item.end - item.start) * len(chunk) / total_chars
            text = wrap_subtitle_text(chunk)
            events.append(
                f"Dialogue: 0,{_format_ass_time(cursor)},{_format_ass_time(chunk_end)},"
                f"{style_name},,0,0,0,,{text}"
            )
            cursor = chunk_end

    output_path = Path(output_path)
    output_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return output_path


def _load_slides_manifest(slides_dir: Path) -> list[dict]:
    manifest_path = slides_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(
            f"{manifest_path} が見つかりません。video-pipelineを再実行して"
            "scene_number付きのスライドを生成し直してください。"
        )
    return json.loads(manifest_path.read_text(encoding="utf-8"))


def _compute_scene_boundaries(
    timeline: list[TimedLine],
) -> dict[int, tuple[float, float]]:
    """シーン番号ごとの(開始時刻, 終了時刻)を計算する。

    シーンの終了時刻は「次のシーン最初のセリフの開始時刻」（最後のシーンは
    タイムライン全体の終了時刻）とする。単純に各セリフのend-startを足すだけ
    だと、セリフ間に挿入した無音の"間"が終了時刻に反映されないため、
    render-video(スライド表示時間)・create-shorts(切り出し位置)の両方が
    この関数を共通で使う。
    """
    scene_start: dict[int, float] = {}
    for item in timeline:
        if item.scene_number not in scene_start:
            scene_start[item.scene_number] = item.start

    ordered_scenes = sorted(scene_start, key=lambda sn: scene_start[sn])
    final_end = timeline[-1].end if timeline else 0.0

    boundaries: dict[int, tuple[float, float]] = {}
    for i, scene_number in enumerate(ordered_scenes):
        start = scene_start[scene_number]
        end = (
            scene_start[ordered_scenes[i + 1]]
            if i + 1 < len(ordered_scenes)
            else final_end
        )
        boundaries[scene_number] = (start, end)
    return boundaries


def _write_scene_boundaries(timeline: list[TimedLine], output_path: Path) -> Path:
    """シーンごとの開始・終了時刻をJSONに保存する。

    create-shortsが「シーン1の終わりまで」のような正確な切り出し位置を
    再利用できるようにするため(以前は目安の秒数+無音検出で切り出し位置を
    推測していたが、BGMが流れているとセリフ間の無音が検出できず、
    結局中途半端な位置で切れてしまう不具合があった)。
    """
    boundaries = _compute_scene_boundaries(timeline)
    data = [
        {"scene_number": scene_number, "start": round(start, 3), "end": round(end, 3)}
        for scene_number, (start, end) in sorted(boundaries.items())
    ]
    output_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return output_path


def _write_shorts_data(
    timeline: list[TimedLine], slides_dir: Path, output_path: Path
) -> Path:
    """create-shortsが縦長レイアウトを組み立てるための素材をJSONに保存する。

    スライドはPNGとして焼き込んだ時点で文字情報が失われるため、
    manifest.jsonに残しておいたスライドの元データ(slide_image_builder.py参照)
    からshorts用の見出し・補足テキストを再構成し、シーンの開始・終了時刻と
    セットで保存する。あわせて、キャラクター立ち絵の口パクをショート動画側でも
    再現できるよう、話者ごとの発話区間(本編の口開閉オーバーレイに使ったのと
    同じタイミング)も保存する。
    """
    manifest = _load_slides_manifest(slides_dir)
    scene_to_datas: dict[int, list[dict]] = {}
    for entry in manifest:
        scene_number = entry.get("scene_number")
        if scene_number is None or "data" not in entry:
            continue
        scene_to_datas.setdefault(scene_number, []).append(entry["data"])

    boundaries = _compute_scene_boundaries(timeline)
    scenes = []
    for scene_number, (start, end) in sorted(boundaries.items()):
        datas = scene_to_datas.get(scene_number)
        # 1シーンに複数スライドが対応する場合も、ショートの短い表示時間では
        # 1シーン1見出しで十分なため、先頭のスライドのテキストだけを使う
        heading, sub_lines = extract_shorts_text(datas[0]) if datas else ("", [])
        scenes.append(
            {
                "scene_number": scene_number,
                "start": round(start, 3),
                "end": round(end, 3),
                "heading": heading,
                "sub_lines": sub_lines,
            }
        )

    speaker_timeline = [
        {
            "speaker": item.speaker,
            "start": round(item.start, 3),
            "end": round(item.end, 3),
            "mouth_open_intervals": [
                [round(start, 3), round(end, 3)]
                for start, end in item.mouth_open_intervals
            ],
            "emotion": item.emotion,
        }
        for item in timeline
    ]

    output_path.write_text(
        json.dumps(
            {"scenes": scenes, "speaker_timeline": speaker_timeline},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return output_path


def _build_visual_timeline(
    timeline: list[TimedLine], slides_dir: Path
) -> list[tuple[Path, float]]:
    """(スライド画像パス, 表示秒数) のリストを、シーンごとの実時間から作る。

    シーンの表示時間は「そのシーン最初のセリフの開始時刻」から「次のシーン
    最初のセリフの開始時刻」までの実時間で計算する(単純に各セリフの
    end-startを足すだけだと、セリフ間に挿入した無音の"間"がシーンの表示時間に
    反映されず、音声の総再生時間より映像が短くなってしまうため)。
    """
    manifest = _load_slides_manifest(slides_dir)

    scene_to_files: dict[int, list[str]] = {}
    for entry in manifest:
        scene_number = entry.get("scene_number")
        if scene_number is None:
            continue
        scene_to_files.setdefault(scene_number, []).append(entry["file"])

    boundaries = _compute_scene_boundaries(timeline)
    ordered_scenes = sorted(boundaries)
    scene_duration = {sn: end - start for sn, (start, end) in boundaries.items()}

    visual_timeline: list[tuple[Path, float]] = []

    for scene_number in ordered_scenes:
        total = scene_duration[scene_number]
        files = scene_to_files.get(scene_number)
        if not files:
            print(
                f"  [警告] シーン{scene_number}に対応するスライドが見つかりません。"
                "直前のスライドの表示を延長します。"
            )
            if visual_timeline:
                prev_path, prev_duration = visual_timeline[-1]
                visual_timeline[-1] = (prev_path, prev_duration + total)
            continue

        per_slide = max(total / len(files), MIN_SLIDE_DURATION_SECONDS)
        if per_slide * len(files) > total:
            # MIN_SLIDE_DURATION_SECONDSの下限を適用すると、このシーンの
            # スライド表示時間の合計が音声の実尺(total)を超えてしまう
            # (1シーンに割り当てられたスライド枚数が多い割にシーンの実時間が
            # 短い場合に起こりうる)。音声トラックと無音の映像トラックは
            # それぞれ独立に結合されるため、ここでオーバーランを許すと
            # 以降の全シーンでスライド表示と該当セリフの音声がズレていく
            # (誤ったスライドが表示された状態で別のセリフの音声が流れる)。
            # 下限より音声との同期を優先し、均等割りにフォールバックする。
            print(
                f"  [警告] シーン{scene_number}はスライド{len(files)}枚に対し実時間が"
                f"{total:.2f}秒と短いため、MIN_SLIDE_DURATION_SECONDS"
                f"({MIN_SLIDE_DURATION_SECONDS}秒)の下限を適用せず均等割りします"
                "(音声とのズレを防ぐため)"
            )
            per_slide = total / len(files)
        for file_name in files:
            visual_timeline.append((slides_dir / file_name, per_slide))

    return visual_timeline


def _compute_slide_transition_times(
    visual_timeline: list[tuple[Path, float]],
) -> list[float]:
    """スライドが切り替わる時刻(2番目以降の各要素の開始時刻)のリストを返す。"""
    times: list[float] = []
    cursor = 0.0
    for i, (_, duration) in enumerate(visual_timeline):
        if i > 0:
            times.append(cursor)
        cursor += duration
    return times


def _render_zoom_clip(
    image_path: Path,
    duration: float,
    output_path: Path,
    fps: int = VIDEO_FPS,
    zoom_rate_per_second: float = SLIDE_ZOOM_RATE_PER_SECOND,
    zoom_max_scale: float = SLIDE_ZOOM_MAX_SCALE,
) -> Path:
    """1枚の静止画から、ゆっくりズームインアウトを繰り返すKen Burns風の短い動画クリップを作る。

    zoompanフィルタは経験上「フレーム数(d)」基準で動くため、指定秒数分
    より少し多めのフレームを生成させ、最後に-tで正確な秒数に切り詰める
    (端数フレームでのズーム量の誤差より、秒数の正確さを優先する)。

    ズーム速度(1秒あたりの倍率増加量)は常に固定する。表示終了時点の倍率を
    固定してしまうと、表示時間が長いスライドほど同じ量を薄く引き延ばす
    ことになりズームがほぼ止まって見えるため。

    倍率はzoom_max_scaleで頭打ちにするが、そこで停止はさせず同じ速度で
    1.0倍まで縮小し、また拡大に転じる三角波として往復させ続ける
    (frame番号onから直接計算する閉じた式で、前フレームのzoom値には依存
    しない)。以前は上限で完全に停止していたため、ナレーションが長く続く
    シーン(上限到達までの時間より長く表示されるスライド)では、まだ喋って
    いるのに画面が静止して見える不具合が実際に発生した。
    """
    frame_count = max(1, round(duration * fps)) + fps  # 余裕を持って多めに生成
    zoom_increment = zoom_rate_per_second / fps
    amplitude = zoom_max_scale - 1.0
    half_period_frames = max(1, round(amplitude / zoom_increment))
    full_period_frames = half_period_frames * 2
    upscale_w = VIDEO_WIDTH * _ZOOM_UPSCALE_FACTOR
    upscale_h = VIDEO_HEIGHT * _ZOOM_UPSCALE_FACTOR
    # x/yを指定しないとzoompanは既定で(0,0)、つまり画面左上を起点にズームする。
    # そのため表示時間が長いスライドほどズームが進むにつれ右端・下端が
    # フレーム外に押し出されて見切れてしまう(実際に発生した不具合)。
    # 中心を起点にズームさせることで、どれだけズームしても画面中央基準で
    # 拡大され、端の内容が見切れないようにする。
    phase = f"mod(on,{full_period_frames})"
    triangle = f"if(lte({phase},{half_period_frames}),{phase},{full_period_frames}-{phase})"
    zoompan_filter = (
        f"scale={upscale_w}:{upscale_h}:force_original_aspect_ratio=increase,"
        f"crop={upscale_w}:{upscale_h},"
        f"zoompan=z='1+{zoom_increment:.8f}*{triangle}':"
        "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
        f"d={frame_count}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps={fps}"
    )
    _run_ffmpeg(
        [
            "-loop",
            "1",
            "-i",
            str(image_path),
            "-vf",
            zoompan_filter,
            "-t",
            f"{duration:.3f}",
            "-r",
            str(fps),
            "-pix_fmt",
            "yuv420p",
            str(output_path),
        ]
    )
    return output_path


def _build_zoom_video_timeline(
    visual_timeline: list[tuple[Path, float]],
    work_dir: Path,
    fps: int = VIDEO_FPS,
) -> list[Path]:
    """静止画スライドのタイムラインを、Ken Burnsズーム付きの動画クリップ群に変換する。

    1枚でも生成に失敗したら、そのクリップだけ諦めて元の静止画表示
    (無ズーム)にフォールバックする(全体を止めるほどの不具合ではないため)。
    """
    clips_dir = work_dir / "_zoom_clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    clip_paths: list[Path] = []
    for i, (image_path, duration) in enumerate(visual_timeline):
        clip_path = clips_dir / f"clip_{i:04d}.mp4"
        try:
            _render_zoom_clip(image_path, duration, clip_path, fps=fps)
            clip_paths.append(clip_path)
        except Exception as exc:  # noqa: BLE001 1枚の失敗で全体を止めない
            print(
                f"  [警告] スライド{i}のズーム映像生成に失敗したため、"
                f"静止表示にフォールバックします: {exc}"
            )
            fallback_path = clips_dir / f"clip_{i:04d}_static.mp4"
            _run_ffmpeg(
                [
                    "-loop",
                    "1",
                    "-i",
                    str(image_path),
                    "-vf",
                    f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}",
                    "-t",
                    f"{duration:.3f}",
                    "-r",
                    str(fps),
                    "-pix_fmt",
                    "yuv420p",
                    str(fallback_path),
                ]
            )
            clip_paths.append(fallback_path)
    return clip_paths


def _write_video_concat_file(paths: list[Path], output_path: Path) -> Path:
    """ffmpeg concat demuxer用の動画クリップリストファイルを書き出す(duration指定なし)。

    各クリップは_render_zoom_clip側で既に正確な表示秒数に切り詰め済みのため、
    画像用のconcatファイルと違いduration指定は不要(むしろ二重に長さを
    指定すると食い違いの元になる)。
    """
    lines = [f"file '{path.resolve()}'" for path in paths]
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


def _write_image_concat_file(
    entries: list[tuple[str, float]], output_path: Path
) -> Path:
    """ffmpeg concat demuxer用の画像リストファイルを書き出す(duration指定あり)。

    entries: [(ファイルパス, 表示秒数), ...]
    最後の要素はconcat demuxerの既知の挙動(最後のdurationが無視される)を
    避けるため、durationなしで同じファイルをもう一度書き足す。
    """
    lines = []
    for path, duration in entries:
        lines.append(f"file '{path}'")
        lines.append(f"duration {duration:.6f}")
    if entries:
        lines.append(f"file '{entries[-1][0]}'")

    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


def _write_audio_concat_file(paths: list[str], output_path: Path) -> Path:
    """ffmpeg concat demuxer用の音声リストファイルを書き出す(duration指定なし)。

    音声は各ファイルをそのまま連結するだけなのでdurationは不要。
    画像用と違い、末尾を重複させるトリックは絶対に行わない
    (durationを使わないこの用途で重複させると、最後のセリフの音声が
    そのまま二重に再生される不具合になる。実際に発生した不具合)。
    """
    lines = [f"file '{path}'" for path in paths]
    output_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return output_path


def assemble_video(
    script_path: str | Path,
    slides_dir: str | Path,
    output_path: str | Path,
    work_dir: str | Path | None = None,
    style_map: dict[str, str] | None = None,
    base_url: str = DEFAULT_BASE_URL,
    bgm_path: str | Path | None = None,
    page_turn_sound: bool = True,
) -> Path:
    """script.md + スライド画像 + VOICEVOX音声から、色分け字幕つきのmp4を組み立てる。

    動画はタイトルスライドを挟まず、冒頭から本編(解説)がそのまま始まる
    (YouTubeのサムネイルはYouTube側の設定で個別に指定するものであり、
    動画自体には焼き込まない)。

    bgm_pathを指定すると、動画全体にBGMを重ねる。動画より短ければ自動的に
    ループ再生し、動画全体の最初と最後にBGM_FADE_SECONDS秒のフェードイン/
    アウトをかける。page_turn_sound=Trueの場合、スライドが切り替わる
    タイミングでassets/sfx/page_turn.mp3を鳴らす。BGM・ページめくり音は
    どちらもセリフの音声より小さい音量(BGM_VOLUME/PAGE_TURN_VOLUME)にする。
    """
    script_path = Path(script_path)
    slides_dir = Path(slides_dir)
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    work_dir = Path(work_dir) if work_dir else output_path.parent / "_video_work"
    work_dir.mkdir(parents=True, exist_ok=True)

    script_text = script_path.read_text(encoding="utf-8")

    print("=== 音声合成中 ===")
    timeline, audio_segments = synthesize_timeline(
        script_text, work_dir / "audio", style_map, base_url
    )

    print("=== 字幕(ASS)を生成中 ===")
    ass_path = _build_ass_subtitle(timeline, work_dir / "captions.ass")

    print("=== スライドの表示時間を計算中 ===")
    visual_timeline = _build_visual_timeline(timeline, slides_dir)

    scene_boundaries_path = _write_scene_boundaries(
        timeline, output_path.parent / "scene_boundaries.json"
    )
    print(f"  シーン境界を保存しました: {scene_boundaries_path}")

    shorts_data_path = _write_shorts_data(
        timeline, slides_dir, output_path.parent / "shorts_data.json"
    )
    print(f"  ショート用データを保存しました: {shorts_data_path}")

    print("=== 音声を結合中 ===")
    audio_concat_path = _write_audio_concat_file(
        [str(path.resolve()) for path in audio_segments],
        work_dir / "audio_concat.txt",
    )
    full_audio_path = work_dir / "full_audio.wav"
    _run_ffmpeg(
        [
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(audio_concat_path),
            "-c",
            "copy",
            str(full_audio_path),
        ]
    )

    print("=== スライド映像を生成中 ===")
    silent_video_path = work_dir / "silent_video.mp4"
    if SLIDE_ZOOM_ENABLED:
        # 各スライドをKen Burns風のゆっくりズーム動画クリップに変換してから
        # 連結する(完全な静止画のまま並べると、シーンを増やしても表示時間中
        # 画面が一切動かず「止まっている」印象を与えてしまうため)
        print("  各スライドにゆっくりズームを適用中(Ken Burns風)...")
        zoom_clip_paths = _build_zoom_video_timeline(visual_timeline, work_dir)
        video_concat_path = _write_video_concat_file(
            zoom_clip_paths, work_dir / "video_clips_concat.txt"
        )
        _run_ffmpeg(
            [
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(video_concat_path),
                "-c",
                "copy",
                str(silent_video_path),
            ]
        )
    else:
        image_concat_path = _write_image_concat_file(
            [(str(path.resolve()), duration) for path, duration in visual_timeline],
            work_dir / "images_concat.txt",
        )
        _run_ffmpeg(
            [
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(image_concat_path),
                # スライド画像の解像度を動画解像度に統一する
                "-vf",
                f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT},fps={VIDEO_FPS},format=yuv420p",
                "-r",
                str(VIDEO_FPS),
                str(silent_video_path),
            ]
        )

    print("=== 音声・映像・字幕を合成中 ===")
    ass_path_arg = _quote_ffmpeg_filter_value(str(ass_path.resolve()))
    fonts_dir_arg = _quote_ffmpeg_filter_value(str(FONTS_DIR.resolve()))

    character_assets = character_asset_paths()
    if character_assets:
        print(f"  立ち絵オーバーレイを合成します: {', '.join(character_assets)}")

    total_duration = _wav_duration_seconds(full_audio_path)

    ffmpeg_inputs = ["-i", str(silent_video_path), "-i", str(full_audio_path)]
    current_label = "0:v"
    input_index = 2  # 0=映像, 1=音声。キャラクター画像・BGM・SEはこの続きから追加する
    filter_stages: list[str] = []

    for speaker, assets in character_assets.items():
        position = CHARACTER_POSITIONS.get(speaker, "left")
        x_expr = (
            str(CHARACTER_MARGIN_X)
            if position == "left"
            else f"main_w-overlay_w-{CHARACTER_MARGIN_X}"
        )
        y_expr = "main_h-overlay_h"
        intervals = [
            interval
            for item in timeline
            if item.speaker == speaker
            # モーラ情報から区間を作れなかった行(空リスト)は、発話区間全体を
            # 開けっぱなしにフォールバックする(口パク無しよりはこちらの方が自然)
            for interval in (item.mouth_open_intervals or [(item.start, item.end)])
        ]
        prefix = CHARACTER_PREFIXES.get(speaker, speaker)
        emotion_groups = _group_non_neutral_emotion_intervals(timeline, speaker)
        # 対応する立ち絵素材(closed/openとも)が実際に用意できる感情だけを
        # 対象にする。ここで絞り込まずemotion_active_rangesを組み立てると、
        # 素材が無い(GEMINI_API_KEY未設定・生成失敗等)感情の区間でも通常
        # 表情のベースレイヤーを非表示にしてしまい、キャラクターがその区間
        # 丸ごと画面から消えてしまう(character_emotion_assets.pyが約束する
        # 「素材が無ければ通常表情にフォールバックする」動作が壊れる)。
        emotion_assets = {
            emotion: (
                character_emotion_assets.get_emotion_asset_path(prefix, emotion, "closed"),
                character_emotion_assets.get_emotion_asset_path(prefix, emotion, "open"),
            )
            for emotion in emotion_groups
        }
        emotion_groups = {
            emotion: intervals_
            for emotion, intervals_ in emotion_groups.items()
            if emotion_assets[emotion][0] is not None and emotion_assets[emotion][1] is not None
        }
        # 表情差分の立ち絵が表示される区間は、通常表情のベースレイヤーを
        # 非表示にする(でないと同じ位置に2枚の立ち絵が同時に描画されて
        # 二重に見えてしまう)。
        emotion_active_ranges = [
            interval
            for intervals_ in emotion_groups.values()
            for interval in intervals_["closed"]
        ]
        # closed/openは別々の立ち絵素材でシルエットが厳密には一致しないため、
        # closedの表示区間からはopenの区間も差し引いて排他的にする(詳細は
        # subtract_rangesのdocstring参照)。
        mouth_open_ranges = subtract_ranges(intervals, emotion_active_ranges)

        ffmpeg_inputs += ["-i", str(assets["closed"])]
        closed_idx = input_index
        input_index += 1
        ffmpeg_inputs += ["-i", str(assets["open"])]
        open_idx = input_index
        input_index += 1

        closed_scaled_label = f"charc{closed_idx}"
        open_scaled_label = f"charo{open_idx}"
        filter_stages.append(
            f"[{closed_idx}:v]{character_filter(speaker, CHARACTER_VIDEO_HEIGHT)}[{closed_scaled_label}]"
        )
        filter_stages.append(
            f"[{open_idx}:v]{character_filter(speaker, CHARACTER_VIDEO_HEIGHT)}[{open_scaled_label}]"
        )

        bg_closed_label = f"bg{input_index}c"
        # まず口を閉じた状態を常時オーバーレイ(=待機中のデフォルト表示。ただし
        # 表情差分の立ち絵が表示される区間・口を開いている区間は除く)し、
        # その上に口を開いた状態を、そのキャラクターが喋っている区間だけ重ねる。
        # closed/openを必ず排他的な区間にする理由はsubtract_rangesのdocstring
        # 参照。区間数が多い(セリフの多い長尺動画)場合、1つのenable式に収まらず
        # ffmpegの式パーサが失敗するため、append_overlay_stageで
        # MAX_ENABLE_EXPR_TERMSごとにoverlay段を分割する
        filter_stages.append(
            f"[{current_label}][{closed_scaled_label}]overlay=x={x_expr}:y={y_expr}:"
            f"enable='{build_exclude_enable_expr(emotion_active_ranges + mouth_open_ranges)}'"
            f"[{bg_closed_label}]"
        )
        current_label = append_overlay_stage(
            filter_stages,
            bg_closed_label,
            open_scaled_label,
            x_expr,
            y_expr,
            mouth_open_ranges,
            f"bg{input_index}o",
        )

        # 表情差分の立ち絵(あれば)を、対応する感情のセリフの区間だけ
        # 通常表情の上から重ねる。closed→openの順に重ねることで、同じ
        # 感情内でも口パクが再現される(通常表情と同じ仕組み)。emotion_groupsは
        # 既にclosed/open両方の素材が揃っている感情だけに絞り込み済みなので、
        # ここで再度Noneチェックする必要はない(get_emotion_asset_pathも
        # 二重に呼ばない)。
        for emotion, emotion_intervals in emotion_groups.items():
            closed_e_path, open_e_path = emotion_assets[emotion]

            ffmpeg_inputs += ["-i", str(closed_e_path)]
            closed_e_idx = input_index
            input_index += 1
            ffmpeg_inputs += ["-i", str(open_e_path)]
            open_e_idx = input_index
            input_index += 1

            closed_e_label = f"chare{closed_e_idx}"
            open_e_label = f"chare{open_e_idx}"
            filter_stages.append(
                f"[{closed_e_idx}:v]{character_filter(speaker, CHARACTER_VIDEO_HEIGHT)}[{closed_e_label}]"
            )
            filter_stages.append(
                f"[{open_e_idx}:v]{character_filter(speaker, CHARACTER_VIDEO_HEIGHT)}[{open_e_label}]"
            )

            # emotion側もclosed/open(別々の立ち絵素材)を排他的な区間にする
            # (subtract_rangesのdocstring参照)。
            current_label = append_overlay_stage(
                filter_stages,
                current_label,
                closed_e_label,
                x_expr,
                y_expr,
                subtract_ranges(emotion_intervals["closed"], emotion_intervals["open"]),
                f"bg{input_index}ec",
            )
            current_label = append_overlay_stage(
                filter_stages,
                current_label,
                open_e_label,
                x_expr,
                y_expr,
                emotion_intervals["open"],
                f"bg{input_index}eo",
            )

    filter_stages.append(
        f"[{current_label}]ass=filename={ass_path_arg}:fontsdir={fonts_dir_arg}[vout]"
    )

    # --- 音声側: セリフに加えてBGM・ページめくり音を混ぜる ---
    audio_labels = ["1:a:0"]

    if bgm_path and Path(bgm_path).exists():
        print(f"  BGMを合成します: {bgm_path}")
        # -stream_loop -1 で無限ループ入力にし、atrimで動画の長さぴったりに
        # 切り詰める(=BGMが動画より短くても自動的に連続再生される)
        ffmpeg_inputs += ["-stream_loop", "-1", "-i", str(Path(bgm_path).resolve())]
        bgm_idx = input_index
        input_index += 1
        fade_out_start = max(0.0, total_duration - BGM_FADE_SECONDS)
        filter_stages.append(
            f"[{bgm_idx}:a]atrim=0:{total_duration:.3f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={BGM_FADE_SECONDS},"
            f"afade=t=out:st={fade_out_start:.3f}:d={BGM_FADE_SECONDS},"
            f"volume={BGM_VOLUME}[bgm]"
        )
        audio_labels.append("bgm")
    elif bgm_path:
        print(
            f"  [警告] BGMファイルが見つかりません: {bgm_path}（BGM無しで続行します）"
        )

    transition_times = (
        _compute_slide_transition_times(visual_timeline) if page_turn_sound else []
    )
    if transition_times and PAGE_TURN_SFX_PATH.exists():
        print(f"  ページめくり音を{len(transition_times)}箇所に合成します")
        ffmpeg_inputs += ["-i", str(PAGE_TURN_SFX_PATH)]
        sfx_idx = input_index
        input_index += 1

        if len(transition_times) == 1:
            delay_ms = int(transition_times[0] * 1000)
            filter_stages.append(
                f"[{sfx_idx}:a]adelay={delay_ms}:all=1,volume={PAGE_TURN_VOLUME}[se_mixed]"
            )
        else:
            split_labels = "".join(f"[se{i}]" for i in range(len(transition_times)))
            filter_stages.append(
                f"[{sfx_idx}:a]asplit={len(transition_times)}{split_labels}"
            )
            delayed_refs = []
            for i, t in enumerate(transition_times):
                delay_ms = int(t * 1000)
                filter_stages.append(f"[se{i}]adelay={delay_ms}:all=1[sed{i}]")
                delayed_refs.append(f"[sed{i}]")
            filter_stages.append(
                "".join(delayed_refs)
                + f"amix=inputs={len(transition_times)}:duration=longest:normalize=0,"
                f"volume={PAGE_TURN_VOLUME}[se_mixed]"
            )
        audio_labels.append("se_mixed")

    if len(audio_labels) == 1:
        audio_map_args = ["-map", audio_labels[0]]
    else:
        mix_inputs = "".join(f"[{label}]" for label in audio_labels)
        filter_stages.append(
            f"{mix_inputs}amix=inputs={len(audio_labels)}:duration=first:normalize=0[aout]"
        )
        audio_map_args = ["-map", "[aout]"]

    _run_ffmpeg(
        [
            *ffmpeg_inputs,
            "-filter_complex",
            ";".join(filter_stages),
            "-map",
            "[vout]",
            *audio_map_args,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(output_path),
        ]
    )

    print(f"\n完了: {output_path}")
    return output_path
