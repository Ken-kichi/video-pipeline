"""Claude APIを呼び出す共通処理。

各エージェントはこのモジュールの関数経由でのみClaudeを呼び出す。
呼び出し方法を一箇所に集約しておくことで、モデル変更やリトライ処理の
修正が1箇所で済むようにしている。
"""

import json
import re

from anthropic import Anthropic

from video_pipeline import usage_tracker
from video_pipeline.config import MAX_TOKENS

_client: Anthropic | None = None

# 出力がmax_tokensで打ち切られた場合、この上限まで倍々に増やして再生成する。
# ストリーミングAPI(messages.stream)を使っているため、非ストリーミングAPIの
# 21333というmax_tokensの上限は適用されない。claude-sonnet-5は最大128,000
# トークンまで出力できるため、そこに余裕を持たせた値を上限にする。
MAX_TOKENS_CEILING = 64000


def get_client() -> Anthropic:
    """Anthropicクライアントをシングルトンで返す。

    ANTHROPIC_API_KEY環境変数からAPIキーを読み込む(anthropicライブラリの標準動作)。
    """
    global _client
    if _client is None:
        _client = Anthropic()
    return _client


def _build_user_content(user: str, cache_prefix: str | None) -> str | list[dict]:
    """user本文を組み立てる。cache_prefixがあれば、その末尾にキャッシュ境界を置く。

    プロンプトキャッシュは「tools→system→messages」の先頭から境界までの
    完全一致で効く。そのため、ループの各回で変わらない部分(元記事・台本など)を
    cache_prefixとして先頭に渡し、毎回変わる部分(現在の成果物・フィードバック)を
    userに渡す。キャッシュの読み出しは通常の入力の約10%、書き込みは約125%の単価。
    境界までがモデルごとの最小トークン数に満たない場合、APIは何もせず通常課金になる。
    """
    if not cache_prefix:
        return user
    return [
        {
            "type": "text",
            "text": cache_prefix,
            "cache_control": {"type": "ephemeral"},
        },
        {"type": "text", "text": user},
    ]


def _generate_with_truncation_retry(
    system: str,
    user: str,
    model: str,
    max_tokens: int,
    effort: str | None = None,
    max_attempts: int = 3,
    cache_prefix: str | None = None,
) -> str:
    """max_tokens到達による出力の途中切れを検知し、上限を増やして再生成する。

    スライド数や台本が長くなるとJSON/テキストがmax_tokensに達して途中で
    切れることがある(スライドエージェントで実際に発生した不具合)。
    レスポンスのstop_reasonが"max_tokens"の場合、切り詰めずに上限を倍増して
    最初から生成し直す(部分的な継ぎ足しは行わない。JSON構造が壊れるため)。
    """
    current_max_tokens = max_tokens
    # effortは思考の深さと全体のトークン消費を制御する(output_config内で指定する)。
    # 未指定ならキーごと送らず、モデルのデフォルトに任せる
    extra = {"output_config": {"effort": effort}} if effort else {}
    content = _build_user_content(user, cache_prefix)
    last_text = ""
    for attempt in range(max_attempts):
        with get_client().messages.stream(
            model=model,
            max_tokens=current_max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            **extra,
        ) as stream:
            response = stream.get_final_message()
        usage_tracker.record(model, response.usage)
        text = "".join(block.text for block in response.content if block.type == "text")
        last_text = text
        if response.stop_reason != "max_tokens":
            return text

        if attempt < max_attempts - 1 and current_max_tokens < MAX_TOKENS_CEILING:
            current_max_tokens = min(current_max_tokens * 2, MAX_TOKENS_CEILING)
            print(
                f"  [警告] 出力がトークン上限で打ち切られました。"
                f"max_tokensを{current_max_tokens}に増やして再生成します"
            )
        else:
            print(
                f"  [警告] max_tokens={current_max_tokens}でも出力が打ち切られました。"
                "内容が不完全な可能性があります"
            )
            break

    return last_text


def call_text(
    system: str,
    user: str,
    model: str,
    max_tokens: int = MAX_TOKENS,
    effort: str | None = None,
    cache_prefix: str | None = None,
) -> str:
    """Claudeにテキスト生成を依頼し、テキスト本文を返す。

    cache_prefixを渡すと、userの前に連結される形でプロンプトキャッシュの対象になる
    (ループの各回で同じ内容になる部分だけを渡すこと)。

    modelは呼び出し側(各エージェント)が役割に応じて明示的に指定する
    (config.MODEL_GENERATE / MODEL_EVALUATE / MODEL_EXTRACT のいずれか)。
    effortも同様に、役割に対応するconfig.EFFORT_*を呼び出し側が渡す(Noneなら未指定)。
    """
    return _generate_with_truncation_retry(
        system, user, model, max_tokens, effort, cache_prefix=cache_prefix
    )


def _strip_code_fence(text: str) -> str:
    """```json ... ``` のようなコードフェンスを取り除く。"""
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, flags=re.DOTALL)
    if match:
        return match.group(1).strip()
    return text


_SCORE_FEEDBACK_RE = re.compile(
    r'^\s*\{\s*"score"\s*:\s*(-?\d+)\s*,\s*"feedback"\s*:\s*"(.*)"\s*\}\s*$',
    flags=re.DOTALL,
)


def _repair_score_feedback(text: str) -> dict | None:
    """評価エージェントの {"score": N, "feedback": "..."} 形式の救済パース。

    feedback本文に「そう/その通り」のようなエスケープされていないASCIIの
    二重引用符が混ざると、JSONとして不正になる(評価フィードバックは台本の
    セリフを引用することが多く、起こりやすい)。この形式に限って、score(整数)と
    feedback(最初の"feedback":"〜最後の"}まで)を正規表現で取り出す。
    形式に合わなければNoneを返し、呼び出し側が通常の再試行に進む。
    """
    match = _SCORE_FEEDBACK_RE.match(text)
    if match is None:
        return None
    feedback = match.group(2).replace("\\n", "\n").replace('\\"', '"')
    return {"score": int(match.group(1)), "feedback": feedback}


def call_json(
    system: str,
    user: str,
    model: str,
    max_tokens: int = MAX_TOKENS,
    retries: int = 2,
    effort: str | None = None,
    cache_prefix: str | None = None,
) -> dict:
    """Claudeに『JSONのみ』を返すよう依頼し、パース済みdictを返す。

    パースに失敗した場合(JSON構文として不正な場合はもちろん、構文的には
    正しいJSONでもトップレベルがdictでない場合も含む)、失敗した旨を
    Claudeに伝えて再試行する(max_tokens到達による打ち切りは
    _generate_with_truncation_retry側で別途トークン上限を増やして対処される)。
    """
    full_system = (
        system + "\n\n重要: 出力はJSONオブジェクトのみとすること。"
        "前置き・説明文・コードフェンス(```)は一切含めないこと。"
    )
    current_user = user
    last_raw = ""
    for attempt in range(retries + 1):
        raw = call_text(
            full_system,
            current_user,
            model=model,
            max_tokens=max_tokens,
            effort=effort,
            cache_prefix=cache_prefix,
        )
        last_raw = raw
        cleaned = _strip_code_fence(raw)
        try:
            parsed = json.loads(cleaned)
            if not isinstance(parsed, dict):
                raise json.JSONDecodeError(
                    f"expected a JSON object, got {type(parsed).__name__}",
                    cleaned,
                    0,
                )
            return parsed
        except json.JSONDecodeError:
            repaired = _repair_score_feedback(cleaned)
            if repaired is not None:
                print("  [警告] 評価JSONが不正だったため、score/feedbackを抽出して救済しました")
                return repaired
            if attempt == retries:
                break
            current_user = (
                f"{user}\n\n直前の出力はJSONとしてパースできませんでした:\n{raw}\n"
                "JSONオブジェクトのみを出力してください。"
            )
    raise ValueError(
        f"ClaudeからのJSON応答のパースに失敗しました。最終応答:\n{last_raw}"
    )
