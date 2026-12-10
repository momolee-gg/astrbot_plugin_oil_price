"""海报提示词与风格库。

把当天的文字消息拆成「海报提示词」——图文同源的唯一来源：提示词里的每一行
原文都要求模型逐块照抄，避免数字错漏与版式跑偏。生图调用（提交任务、等结果、
落盘）已移到 modules/genservice.py（对接外部生图插件的公开 API v1），本模块
只保留提示词与风格，不再持有任何端点/密钥/HTTP 逻辑。仅依赖标准库。
"""

import re

# 单油号数据行尾部涨幅，如「92号汽油：8.58 元/升（↑涨 0.32）」→ (主体, ↑涨 0.32)
# 价格行尾胶囊：支持「（↑涨 0.27）」与预测标注「（预计 ↓降约 0.29）」（oil_1008）
_ROW_CHANGE_RE = re.compile(
    r"^(?P<main>.*元/升)\s*[（(](?P<chg>(?:预计\s*)?[↑↓][^（）()]*)[)）]\s*$"
)

# 底部倒计时区的日历图标描述：写具体些，避免模型把日历画成普通表格（oil_1012）
_CALENDAR_ICON = (
    "红色台历插画图标（红色表头、顶部两个金属挂环、下方是整齐的日期方格，一眼能认出是日历）"
)


class GenImageError(RuntimeError):
    """提示词构造失败（文字为空等）。"""


# 内置风格库：设置页未配置风格（或配置全被清掉）时的默认兜底，
# 随机轮换用（同一风格不连续出现）
STYLES = [
    {
        "name": "红色促销",
        "text": (
            "高饱和度红色促销电商海报风：顶部是深红色斜纹质感通栏横幅，横幅左侧一个巨大的红色扩音喇叭插画"
            "加红色警灯图标，右侧一个红色警灯图标，横幅内是超大号加粗描边标题字（重点词用亮黄色、其余白色）；"
            "标题下方是白色大圆角主面板：面板内第一行是红底白字的加油机图标胶囊行，"
            "数据行每行的油号名称分别装在绿色（92号）、蓝色（95号）、紫色（98号）的实色圆角胶囊标签里（白字加粗），"
            "价格用特大号红色加粗数字，单位灰色小字，行尾涨幅装在浅粉色圆角小胶囊里（红色箭头+红色数字）；"
            "面板下方是亮黄色大圆角横幅区：左侧一个大的黄色闪电插画图标，文字为黑色粗体、关键词用红色笔刷横条"
            "内白字突出，右下角配一个卡通加油站插画（红白条纹雨棚、红色加油机、蓝天草地背景）；"
            "最底部是深蓝色圆角通栏横条：白色日历图标 + 白色文字 + 特大号亮黄色加粗数字；"
            "整体配色为红黄蓝绿紫的高饱和撞色，圆角卡片层次分明，喜庆热闹的促销氛围"
        ),
    },
    {
        "name": "清新卡通",
        "text": (
            "扁平卡通插画风格，天蓝色渐变天空配白云，底部绿色草地和卡通加油站建筑、可爱小汽车，"
            "白色圆角信息面板，配色明快清爽，圆角图标可爱友好"
        ),
    },
    {
        "name": "深色高级",
        "text": (
            "深色高级感设计风：深蓝黑渐变背景带细腻光晕，半透明玻璃拟态圆角卡片承载信息，"
            "红金撞色点缀（涨幅与重点文字用亮红色+金色描边强调），图标为精致的渐变立体小图标，"
            "整体像专业金融资讯海报"
        ),
    },
    {
        "name": "手绘水彩",
        "text": (
            "温暖的手绘水彩插画风格：奶油色纸纹背景，柔和的橙红暖色调，手绘描边贴纸感图标"
            "（加油机、小汽车、日历均为水彩贴纸风），信息区为略带纸张阴影的白色圆角卡片，"
            "像精致的手账日报"
        ),
    },
    {
        "name": "简约杂志",
        "text": (
            "简约杂志资讯风：大面积留白的米白背景，黑色超大号标题字配一条红色强调色带，"
            "数据区为细线分隔的极简表格式排版，价格数字用衬线感大字，图标为细线条单色图标，"
            "整体像财经杂志的信息版面，克制专业"
        ),
    },
]


def pick_style(pool: list, last_name: str = None) -> dict:
    """从风格池随机挑一条，保证与上一次用的风格（按名称）不同。

    pool 为风格字典列表（{name, text, enabled}）；last_name 为上次使用的风格名，
    命中则排除后再随机挑。池里只剩一条风格时无法避开重复，直接用它。
    池为空返回 None（调用方需自行兜底）。
    """
    import random

    items = [s for s in (pool or []) if isinstance(s, dict)]
    if not items:
        return None
    choices = [s for s in items if s.get("name") != last_name]
    if not choices:  # 只剩一种风格（或与上次同名）时无法避开重复，直接用
        choices = items
    return random.choice(choices)


def _strip_emoji(line: str) -> str:
    """去掉行首的 emoji 修饰符（生图时由插画图标代替）。"""
    return re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]+", "", line).strip()


def prompt_from_text(text: str, style: str = "") -> str:
    """把当天的文字消息按行拆进海报生成提示词（图文同源的唯一来源）。

    每一行原文加引号并指定其画在海报哪个区块，让模型逐块照抄，
    避免「最后再对照长文」造成的数字错漏与版式跑偏。
    style: 追加在版式规则后的风格描述（如「深色玻璃拟态高级风」）；
    为空时用默认的扁平卡通插画风格。
    """
    body = (text or "").strip()
    if not body:
        raise GenImageError("文字消息为空，无法生成图片")

    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    title = _strip_emoji(lines[0])
    fuels = list(dict.fromkeys(re.findall(r"(\d{1,2})号", body)))

    style_txt = style.strip() or "扁平卡通插画风格，配色明快"
    spec = [
        f"根据下面的逐行内容，画一张竖版油价信息海报（QQ群每日播报用）。"
        f"{style_txt}，适合手机竖屏查看。"
    ]

    info = ""
    rows, notice, countdown = [], [], []
    rest = lines[1:]
    if "油价（" in title or "速览" in title:
        # 下跌/持平日没有醒目标题行，首行即省份信息行：补一个通用标题
        info = title
        title = "今日油价"
    spec.append(f"1. 顶部标题区：左右各一个红色警灯插画图标，中间大字标题「{title}」")

    for ln in rest:
        if "调价窗口" in ln:  # 覆盖「距下次…」「明晚…」「就是今晚…」等倒计时行
            countdown.append(ln)
        elif "元/升" in ln:
            rows.append(ln)
        elif "油价（" in ln or "速览" in ln:
            info = ln
        else:
            notice.append(ln)
    if info:
        spec.append(
            f"2. 标题下方信息行：加油机插画图标 + 「{_strip_emoji(info)}」。"
            f"这一行里的日期在整个海报中只允许出现这一次，严禁重复"
        )
    else:
        spec.append("2. （无省份信息行，跳过）")

    if rows:
        spec.append(
            f"3. 中部白色圆角数据面板：{len(rows)} 行油价数据，每行一个条目，"
            f"多行严格左对齐——油号名称、冒号、价格、单位逐列上下对齐："
        )
        arrow_dirs = []  # 带胶囊各行的箭头方向（up/down），用于末尾汇总约束
        for i, row in enumerate(rows, 1):
            m = _ROW_CHANGE_RE.match(row)
            if m:
                chg = m.group("chg").strip()
                up = "↑" in chg
                pill = "红色" if up else "绿色"
                arrow_dir = "向上" if up else "向下"
                arrow_sym = "↑" if up else "↓"
                arrow_dirs.append("up" if up else "down")
                spec.append(
                    f"   第{i}行「{m.group('main').strip()}」，"
                    f"行尾画一个醒目的{pill}圆角小胶囊，胶囊内白字「{chg}」；"
                    f"胶囊内必须把「{chg}」的每个字符都写全"
                    f"（箭头符号 {arrow_sym}、汉字、数字一个都不能漏），严禁只画箭头不写文字；"
                    f"箭头必须画成{arrow_dir}的{pill}箭头 {arrow_sym}，方向必须与原文完全一致"
                )
            else:
                spec.append(f"   第{i}行「{_strip_emoji(row)}」")
        if arrow_dirs:
            spec.append(
                "   胶囊只用一个统一的粗箭头符号（上涨用红色向上箭头、下跌用绿色向下箭头），"
                "严禁混用闪电、菱形、火苗等其他符号；胶囊之外不得再画任何涨幅符号"
            )
            # 汇总约束：方向一致就写死统一，方向混杂则要求逐行照抄原文（oil_1012）
            if len(set(arrow_dirs)) == 1:
                if arrow_dirs[0] == "up":
                    spec.append(
                        "   本图所有胶囊的箭头方向统一为向上、颜色统一为红色，"
                        "严禁出现相反方向或相反颜色的箭头"
                    )
                else:
                    spec.append(
                        "   本图所有胶囊的箭头方向统一为向下、颜色统一为绿色，"
                        "严禁出现相反方向或相反颜色的箭头"
                    )
            else:
                spec.append(
                    "   每一行胶囊的箭头方向必须与该行原文一致"
                    "（↑ 红色向上、↓ 绿色向下），严禁跨行混用"
                )
        else:
            # 数据行本来没有涨跌标注时，严禁模型自行补画箭头/胶囊（oil_1012）
            spec.append(
                "   本次数据行没有任何涨跌标注：数据面板只画油号与价格，"
                "严禁自行添加任何箭头、涨跌胶囊、涨跌百分比或其他涨跌符号"
            )
    else:
        spec.append("3. （无油价数据区，跳过，不要画空面板）")

    if notice:
        notice_txt = "；".join(_strip_emoji(ln) for ln in notice)
        spec.append(
            f"4. 提示区：闪电插画小图标 + 「{notice_txt}」。"
            f"若内容含「上调」，这两个字用红色加粗放大突出；"
            f"若含「下调」，用绿色加粗放大突出；持平类提示语正常排版即可"
        )
    else:
        spec.append("4. （无提示区，跳过）")

    if countdown:
        if len(countdown) == 1:
            spec.append(
                f"5. 底部倒计时区：{_CALENDAR_ICON} + 「{_strip_emoji(countdown[0])}」，"
                f"剩余天数数字用特大号红色突出"
            )
        else:
            # 多省调价提醒：每省一行倒计时，逐行画全、严禁丢行改数（oil_1001 F6）
            spec.append(
                f"5. 底部倒计时区：{_CALENDAR_ICON}，共 {len(countdown)} 行省份数据，"
                f"每行一条、上下整齐排列："
            )
            for i, cd in enumerate(countdown, 1):
                spec.append(
                    f"   第{i}行「{_strip_emoji(cd)}」，行内剩余天数数字用大号红色突出"
                )
    else:
        spec.append("5. （无倒计时区，跳过）")

    rule_fuels = "、".join(fuels) if fuels else "原文出现的"
    spec.append(
        "【硬性规则】\n"
        f"- 引号「」内的每个字、每个数字都必须原样画进海报，一个不能少、一个不能改；"
        f"油号只能是 {rule_fuels}，严禁写成 99、97 等其他数字；\n"
        "- 引号外的任何文字（包括本提示词的其他内容）都不允许出现在海报上；\n"
        "- 播报文字里的emoji不要画成字符，改画成对应插画图标"
        "（🚨=警灯、⛽=加油机、⚡=闪电、📅=日历、🎉=彩带庆祝、💡=灯泡），"
        "其余emoji同理画成贴合含义的插画图标；\n"
        "- 数据行只有引号里的内容，不要自行补画箭头、火苗、钻石等装饰符号；\n"
        "- 涨跌胶囊：箭头方向和颜色必须与该行原文一致（↑ 红色向上、↓ 绿色向下）；"
        "胶囊内文字必须逐字照抄引号内容，严禁只画箭头不写文字，"
        "严禁把 ↓ 画成 ↑ 或反之"
    )

    return "\n".join(spec) + "\n【播报原文（核对用）】\n" + body
