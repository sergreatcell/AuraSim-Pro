"""AutoEq official index and ParametricEQ preset downloader."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin

import requests

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
INDEX_PATH = DATA_DIR / "autoeq_index.json"
BUNDLE_PATH = DATA_DIR / "bundled_presets.json"
CUSTOM_PATH = DATA_DIR / "custom_presets.json"
CUSTOM_SOURCES_PATH = DATA_DIR / "custom_sources.json"
INDEX_URL = "https://raw.githubusercontent.com/jaakkopasanen/AutoEq/master/results/README.md"
INDEX_URLS = {
    "README.md": INDEX_URL,
    "INDEX.md": "https://raw.githubusercontent.com/jaakkopasanen/AutoEq/master/results/INDEX.md",
}
USER_AGENT = "AuraSimPro/1.0 (+AutoEq preset client)"
EDM_CATEGORY = "edm_clean_u"
MY_SOURCE_IDS = (
    "airpods4_anc", "akg_k67", "dunu_dn2000j", "xba_a2_source",
    "he400se_source", "dt880_source", "mdr_z7_source", "er4sr_source",
    "zero2_source",
)

# Candidate order is deliberate: exact standard versions first, then explicitly
# requested earpad/module variants. No measured text is ever synthesized here.
def _spec(
    id: str, name: str, role: str, category: str, style: str,
    *candidates: str, source_type: str = "unknown", tags: tuple[str, ...] = (),
    price_cny: int | None = None, price_note: str = "", discontinued: bool = False,
) -> dict[str, Any]:
    result = {
        "id": id, "name": name, "role": role, "category": category,
        "style": style, "candidates": list(candidates) or [name],
        "tags": list(tags),
    }
    if role == "source":
        result["source_type"] = source_type
    if price_cny is not None:
        result["price_cny"] = price_cny
    if price_note:
        result["price_note"] = price_note
    if discontinued:
        result["discontinued"] = True
    return result


BUNDLED = [
    _spec("airpods4_anc", "Apple AirPods 4 (ANC on)", "source", "source", "默认源耳机 · 半入耳", source_type="open_ear"),
    _spec("airpods4", "Apple AirPods 4", "source", "source", "备用源耳机 · 半入耳", source_type="open_ear"),
    _spec("airpods5", "Apple AirPods 5", "source", "source", "新一代半入耳 · 自适应音频", source_type="open_ear"),
    _spec("airpodspro2", "Apple AirPods Pro 2", "source", "source", "密闭入耳 · ANC 参考", "Apple AirPods Pro2", "Apple Airpods Pro 2", "Apple AirPods Pro (2nd generation)", source_type="sealed_iem"),
    _spec("airpodspro3", "Apple AirPods Pro 3", "source", "source", "新一代密闭入耳 · ANC", source_type="sealed_iem"),
    _spec("zero2_source", "7Hz x Crinacle Zero 2", "source", "source", "Crinacle 联名参考 · 百元科学塞", "7Hz Salnotes Zero 2", source_type="sealed_iem"),
    _spec("er4sr_source", "Etymotic ER4SR", "source", "source", "Etymotic ER4SR / ER4SE · 中性高解析", "Etymotic ER4SR", "Etymotic ER4S", source_type="sealed_iem"),
    _spec("xba_a2_source", "Sony XBA-A2", "source", "source", "索尼圈铁 · 温润流行", source_type="sealed_iem"),
    _spec("mdr_z7_source", "Sony MDR-Z7", "source", "source", "索尼封闭大耳 · 厚实低频", source_type="closed_over_ear"),
    _spec("dunu_dn2000j", "DUNU DN-2000J", "source", "source", "达音科圈铁 · 清亮高解析", "DUNU DN2000J", "DUNU DN2000", "DN-2000J", "DN2000J", source_type="sealed_iem"),
    _spec("vivo_tws4", "Vivo TWS 4", "source", "source", "降噪真无线 · 默认调音", "Vivo TWS 4 (ANC on, Default)", "Vivo TWS 4", source_type="sealed_iem"),
    _spec("akg_k67", "AKG K67 Tiesto", "source", "source", "封闭压耳 · DJ 流行监听", "AKG K67 Tiesto", "AKG K67", source_type="closed_on_ear"),
    _spec("dt880_source", "Beyerdynamic DT 880", "source", "source", "半开放经典 · 平衡通透", "Beyerdynamic DT 880 (250 Ohm)", "Beyerdynamic DT 880", source_type="semi_open_over_ear"),
    _spec("he400se_source", "HIFIMAN HE400se", "source", "source", "开放平板 · 宽松高性价比", "HIFIMAN HE400se (stealth magnet)", "HIFIMAN HE400se (non-stealth magnet)", "HIFIMAN HE400se", source_type="open_over_ear"),
    _spec("flat", "Flat / Bypass (无矫正)", "source", "source", "不施加耳机矫正", source_type="unknown"),
    _spec("he1", "Sennheiser HE 1", "target", "flagship_over_ear", "50万森海大奥二代 · 静电天花板", "Sennheiser HE 1 Orpheus 2", "Sennheiser HE 1"),
    _spec("hd800s", "Sennheiser HD 800 S", "target", "flagship_over_ear", "声场大耳之王 · 宽广通透"),
    _spec("susvara", "HIFIMAN Susvara", "target", "flagship_over_ear", "顶级平板 · 空气感标杆"),
    _spec("susvara_unveiled", "HIFIMAN Susvara Unveiled", "target", "flagship_over_ear", "开放式新旗舰平板"),
    _spec("utopia", "Focal Utopia", "target", "flagship_over_ear", "乌托邦铍振膜 · 极致瞬态"),
    _spec("stax_sr009s", "Stax SR-009S", "target", "flagship_over_ear", "日本顶级静电 · 纤毫毕现", "Stax SR-009S", "Stax SR-009"),
    _spec("mdr_z1r", "Sony MDR-Z1R", "target", "flagship_over_ear", "索尼大耳旗舰 · 宏大厅堂感"),
    _spec("lcdx", "Audeze LCD-X", "target", "flagship_over_ear", "美式平板监听 · 扎实低频"),
    _spec("meze_empyrean", "Meze Empyrean", "target", "flagship_over_ear", "艺术平板 · 温润宽松", "Meze Empyrean", "Meze Elite (hybrid earpads)"),
    _spec("beyerdynamic_t1", "Beyerdynamic T1", "target", "flagship_over_ear", "拜亚特斯拉旗舰", "Beyerdynamic T1 (2nd Gen)", "Beyerdynamic T1 (3rd Gen)", "Beyerdynamic T1"),
    _spec("sr_x9000", "Stax SR-X9000", "target", "flagship_over_ear", "日本静电新皇 · 极致细节"),
    _spec("sr009", "Stax SR-009", "target", "flagship_over_ear", "经典静电参考 · 清冷透明"),
    _spec("sr007mk2", "Stax SR-007 Mk2", "target", "flagship_over_ear", "暖厚传奇静电 · 宽松自然", "Stax SR-007 Mk2.5", "Stax SR-007"),
    _spec("srl700", "Stax SR-L700", "target", "flagship_over_ear", "方壳经典静电 · 轻盈细腻"),
    _spec("he90", "Sennheiser HE 90 Orpheus", "target", "flagship_over_ear", "初代大奥 · 丝滑静电韵味"),
    _spec("abyss_1266", "Abyss AB-1266 Phi TC", "target", "flagship_over_ear", "深渊刑具平板 · 低频核弹", "Abyss AB1-266 Phi TC", "Abyss AB-1266 Phi"),
    _spec("zmf_verite_closed", "ZMF Verite Closed", "target", "flagship_over_ear", "手工木碗 · 温润模拟韵味", "ZMF Verite Closed", "ZMF Atrium"),
    _spec("stealth", "Dan Clark Audio Stealth", "target", "flagship_over_ear", "声学超材料 · 哈曼参考"),
    _spec("clear_mg", "Focal Clear Mg", "target", "flagship_over_ear", "镁振膜开放大耳 · 清晰华丽", "Focal Clear Mg", "Focal Clear"),
    _spec("stellia", "Focal Stellia", "target", "flagship_over_ear", "封闭大乌 · 精致浓郁"),
    _spec("lcd4", "Audeze LCD-4", "target", "flagship_over_ear", "旗舰平板 · 厚重高密度", "Audeze LCD-4", "Audeze LCD-5"),
    _spec("he1000se", "HIFIMAN HE1000se", "target", "flagship_over_ear", "纳米平板 · 宽松空气感", "HIFIMAN HE1000se", "HIFIMAN HE1000 V2"),
    _spec("edition_xs", "HIFIMAN Edition XS", "target", "flagship_over_ear", "性价比大平板 · 舒展通透"),
    _spec("adx5000", "Audio-Technica ATH-ADX5000", "target", "flagship_over_ear", "铁三角轻盈空气感旗舰"),
    _spec("awkt", "Audio-Technica ATH-AWKT", "target", "flagship_over_ear", "铁家木碗 · 温润女毒", "Audio-Technica ATH-AWKT", "Audio-Technica ATH-W5000"),
    _spec("d9200", "Denon AH-D9200", "target", "flagship_over_ear", "天龙竹木碗 · 流行旗舰"),
    _spec("th900mk2", "Fostex TH900 mk2", "target", "flagship_over_ear", "丰达漆器红碗 · 澎湃凌厉", "Fostex TH900mk2", "Fostex TH900"),
    _spec("yh5000se", "Yamaha YH-5000SE", "target", "flagship_over_ear", "雅马哈旗舰平板 · 自然开阔"),
    _spec("meze109", "Meze 109 Pro", "target", "flagship_over_ear", "木碗动圈 · 温暖活泼"),
    _spec("hd490_mixing", "Sennheiser HD 490 Pro (mixing earpads)", "target", "midfi_studio", "森海新晋监听神机 · 混音精准耳罩"),
    _spec("hd490_producing", "Sennheiser HD 490 Pro (producing earpads)", "target", "midfi_studio", "HD 490 Pro · 制作人温润耳罩"),
    _spec("hd600", "Sennheiser HD 600", "target", "midfi_studio", "三十年不倒的中频人声标杆"),
    _spec("hd650", "Sennheiser HD 650", "target", "midfi_studio", "经典模拟味 · 醇厚耐听"),
    _spec("hd560s", "Sennheiser HD 560S", "target", "midfi_studio", "高性价比直推监听"),
    _spec("k701", "AKG K701", "target", "midfi_studio", "一代女毒大手办 · 空灵宽广"),
    _spec("dt1990pro", "Beyerdynamic DT 1990 Pro", "target", "midfi_studio", "德系犀利监听 · 极高解析", "Beyerdynamic DT 1990 Pro (analytical earpads)", "Beyerdynamic DT 1990 (analytic earpads)", tags=(EDM_CATEGORY,)),
    _spec("dt990pro", "Beyerdynamic DT 990 Pro", "target", "midfi_studio", "经典 V 型调音 · 刺激高频"),
    _spec("r70x", "Audio-Technica ATH-R70x", "target", "midfi_studio", "铁三角自然开放监听"),
    _spec("sundara", "HIFIMAN Sundara", "target", "midfi_studio", "中端高性价比平板标杆", "HIFIMAN Sundara", "HIFIMAN Arya"),
    _spec("mdr7506", "Sony MDR-7506", "target", "midfi_studio", "索尼录音棚经典监听", "Sony MDR-7506", "Sony MDR-MV1"),
    _spec("grado_sr80e", "Grado SR80e", "target", "midfi_studio", "歌德美式摇滚热情调音", "Grado SR80e", "Grado SR80x", "Grado RS1"),
    _spec("cd900st", "Sony MDR-CD900ST", "target", "midfi_studio", "日本录音棚神话 · 贴耳人声"),
    _spec("msr7", "Audio-Technica ATH-MSR7", "target", "midfi_studio", "陌生人妻 · 清亮高频女毒"),
    _spec("m50x", "Audio-Technica ATH-M50x", "target", "midfi_studio", "全球经典 · 流行录音监听"),
    _spec("k712pro", "AKG K712 PRO", "target", "midfi_studio", "哈曼监听教科书 · 开阔均衡"),
    _spec("ex1000", "Sony MDR-EX1000", "target", "legend_iem", "EXK · 一代索神大动圈 · 凌厉通透"),
    _spec("ie800s", "Sennheiser IE 800 S", "target", "legend_iem", "陶瓷微动圈经典 · 精致清亮", tags=(EDM_CATEGORY,)),
    _spec("ie900", "Sennheiser IE 900", "target", "legend_iem", "CNC 旗舰动圈 · 劲道低频与丝滑高频", tags=(EDM_CATEGORY,)),
    _spec("ier_z1r", "Sony IER-Z1R", "target", "legend_iem", "索尼塞皇 · 厅堂级低频声场"),
    _spec("ier_m9", "Sony IER-M9", "target", "legend_iem", "索尼五动铁舞台监听 · 顺滑均衡"),
    _spec("se846", "Shure SE846", "target", "legend_iem", "舒尔经典四动铁 · 贴耳人声与低频炮"),
    _spec("u12t_m15", "64 Audio U12t", "target", "legend_iem", "十二动铁退烧神塞 · m15 Apex", "64 Audio U12t (m15 Apex module)", "64 Audio U12t"),
    _spec("k3003", "AKG K3003", "target", "legend_iem", "经典旗舰圈铁鼻祖", "AKG K3003", "AKG N5005", tags=(EDM_CATEGORY,)),
    _spec("er4xr", "Etymotic ER4XR", "target", "legend_iem", "小四监听 · 极致直白解析", "Etymotic ER4XR", "Etymotic ER4SR"),
    _spec("blessing3", "Moondrop Blessing 3", "target", "legend_iem", "水月雨现代哈曼 · 二次元标杆", "Moondrop Blessing 3", "Moondrop Variations"),
    _spec("monarch_mk2", "ThieAudio Monarch MKII", "target", "legend_iem", "现代圈铁静标杆", "ThieAudio Monarch MKII", "ThieAudio Monarch MKIII"),
    _spec("se535", "Shure SE535", "target", "legend_iem", "舒尔三动铁 · 中频人声神塞"),
    _spec("triplefi10", "Ultimate Ears TripleFi 10", "target", "legend_iem", "UE TF10 · 蓝精灵动铁之王", tags=(EDM_CATEGORY,)),
    _spec("w40", "Westone W40", "target", "legend_iem", "威士顿四动铁 · 温润耐听"),
    _spec("w80", "Westone W80", "target", "legend_iem", "威士顿八动铁 · 宽松流行"),
    _spec("xba_n3", "Sony XBA-N3", "target", "legend_iem", "N3AP · 索尼圈铁流行神塞"),
    _spec("xba_z5", "Sony XBA-Z5", "target", "legend_iem", "索尼经典圈铁 · 低频霸主"),
    _spec("ie600", "Sennheiser IE 600", "target", "legend_iem", "锆合金动圈 · 次旗舰解析"),
    _spec("ie80", "Sennheiser IE 80", "target", "legend_iem", "经典可调低频 · 浓郁流行", "Sennheiser IE 80 (min)", "Sennheiser IE 80 (half)"),
    _spec("ie200", "Sennheiser IE 200", "target", "legend_iem", "轻量微动圈 · 自然均衡"),
    _spec("xelento", "Beyerdynamic Xelento", "target", "legend_iem", "拜亚谢兰图 · 特斯拉微动圈"),
    _spec("e5000", "Final Audio E5000", "target", "legend_iem", "极致温润暖声微动圈"),
    _spec("a8000", "Final Audio A8000", "target", "legend_iem", "纯铍振膜 · 冷艳极致解析"),
    _spec("fw10000", "JVC HA-FW10000", "target", "legend_iem", "万元木振膜 · 动圈传奇"),
    _spec("fx1200", "JVC HA-FX1200", "target", "legend_iem", "经典木振膜 · 浓郁氛围"),
    _spec("andromeda", "Campfire Audio Andromeda", "target", "legend_iem", "仙女座 · 动铁声场神话"),
    _spec("solaris", "Campfire Audio Solaris 2020", "target", "legend_iem", "太阳神 · 圈铁均衡大气", "Campfire Audio Solaris 2020", "Campfire Audio Solaris (pre-2020)"),
    _spec("anole_vx", "qdc Anole VX", "target", "legend_iem", "变色龙 VX · 国产十动铁传奇", tags=(EDM_CATEGORY,)),
    _spec("gemini", "qdc Gemini", "target", "legend_iem", "双子座 · 圈铁热情低频"),
    _spec("qdc8sl", "qdc 8SL", "target", "legend_iem", "八动铁定制参考 · 精准层次", "qdc 8SL", "qdc Neptune", "qdc Tiger"),
    _spec("sa6", "DUNU SA6", "target", "legend_iem", "达音科六动铁 · 细腻均衡", "DUNU SA6 (default mode)", "DUNU SA6 MK2"),
    _spec("zen_pro", "DUNU Zen Pro", "target", "legend_iem", "禅 Pro · 顶级动圈瞬态"),
    _spec("est112", "DUNU EST 112", "target", "legend_iem", "圈铁静混合 · 清透细腻", "DUNU EST 112", "DUNU Glacier", "DUNU Vulkan"),
    _spec("fourte", "64 Audio Fourte", "target", "legend_iem", "tia 旗舰 · 奇特开放声场", "64 Audio Fourte Blanc", "64 Audio Fourte"),
    _spec("u18t", "64 Audio U18t", "target", "legend_iem", "十八动铁 · 参考级细节", "64 Audio U18t", "64 Audio Trio"),
    _spec("odin", "Empire Ears Odin", "target", "legend_iem", "帝国奥丁 · 圈铁静能量之王"),
    _spec("ve8", "Vision Ears VE8", "target", "legend_iem", "德国 VE · 极品丝滑人声", "Vision Ears VE8", "Vision Ears Elysium"),
    _spec("harman", "Harman Target (纯净哈曼标准)", "target", "reference_lifestyle", "仅源矫正 · 科学基准"),
    _spec("airpodsmax", "Apple AirPods Max", "target", "reference_lifestyle", "苹果旗舰头戴对比"),
    _spec("wh1000xm5", "Sony WH-1000XM5", "target", "reference_lifestyle", "主流流行重低音降噪大耳对比"),
    _spec("porta_pro", "Koss Porta Pro", "target", "reference_lifestyle", "高斯 PP · 40年复古暖声传奇小耳机"),
    _spec("beats_studio3", "Beats Studio3 Wireless", "target", "reference_lifestyle", "潮流降噪 · 强劲美式低频"),
    _spec("beats_solo3", "Beats Solo3", "target", "reference_lifestyle", "便携压耳 · 节奏感流行", "Beats Solo3 (2016, wireless)", "Beats Solo3 (wireless, 2019)", "Beats Solo3 Wireless (2018)"),

    # 经典与停产传奇大耳
    _spec("hd800", "Sennheiser HD 800", "target", "flagship_over_ear", "初代 HD800 · 传奇宽阔声场 [停产传奇]", "Sennheiser HD 800", discontinued=True),
    _spec("hd580", "Sennheiser HD 580 Precision", "target", "midfi_studio", "HD 580 Precision · 中频传奇 [停产传奇]", "Sennheiser HD 580 precision", "Sennheiser HD 580", discontinued=True),
    _spec("hd660s", "Sennheiser HD 660S", "target", "midfi_studio", "HD 660S · Dekoni 耳罩实测", "Sennheiser HD 660S (Dekoni Fenestrated Sheepskin Earpads)"),
    _spec("hd660s2", "Sennheiser HD 660S2", "target", "midfi_studio", "HD 660S2 · 新一代中频标杆"),
    _spec("hd599", "Sennheiser HD 599", "target", "midfi_studio", "HD 599 · 开放式入门经典"),
    _spec("momentum4", "Sennheiser Momentum 4 Wireless", "target", "reference_lifestyle", "Momentum 4 · 长续航降噪大耳", "Sennheiser Momentum 4 Wireless", "Sennheiser Momentum 4 Wireless (passive)"),
    _spec("mdr_ma900", "Sony MDR-MA900", "target", "midfi_studio", "绝版 70mm 开放神机 [停产传奇]", discontinued=True),
    _spec("mdr_sa5000", "Sony MDR-SA5000", "target", "flagship_over_ear", "绝版高解析纳米振膜 [停产传奇]", discontinued=True),
    _spec("mdr_z7m2", "Sony MDR-Z7M2", "target", "flagship_over_ear", "封闭旗舰二代 · 厚实低频"),
    _spec("wh1000xm4", "Sony WH-1000XM4", "target", "reference_lifestyle", "主流降噪大耳 · 流行调音", "Sony WH-1000XM4", "Sony WH-1000XM4 (ANC on)"),
    _spec("wf1000xm5", "Sony WF-1000XM5", "target", "reference_lifestyle", "旗舰真无线降噪"),
    _spec("mh755", "Sony MH755", "target", "legend_iem", "50 元传奇神塞 [停产传奇]", discontinued=True),
    _spec("k812", "AKG K812", "target", "flagship_over_ear", "AKG 开放旗舰 · 通透解析"),
    _spec("k612pro", "AKG K612 Pro", "target", "midfi_studio", "AKG 经典开放式监听", "AKG K612 Pro", "AKG K612"),
    _spec("k501", "AKG K501", "target", "midfi_studio", "初代 AKG 女毒 [停产传奇]", discontinued=True),
    _spec("q701", "AKG Q701", "target", "midfi_studio", "昆西琼斯调音 · 开阔人声", "AKG Q701", "AKG Q701 Quincy Jones"),
    _spec("t5p", "Beyerdynamic T5p", "target", "flagship_over_ear", "拜亚封闭特斯拉旗舰", "Beyerdynamic T5p", "Beyerdynamic T5p (serial number 2866)"),
    _spec("dt1770pro", "Beyerdynamic DT 1770 Pro", "target", "midfi_studio", "封闭特斯拉监听 · 扎实低频", "Beyerdynamic DT 1770 Pro (velour earpads)", "Beyerdynamic DT 1770 (velour earpads)"),
    _spec("dt900prox", "Beyerdynamic DT 900 Pro X", "target", "midfi_studio", "新一代开放监听 · 易推均衡"),
    _spec("dt700prox", "Beyerdynamic DT 700 Pro X", "target", "midfi_studio", "新一代封闭监听 · 干净收束"),
    _spec("amiron_home", "Beyerdynamic Amiron Home", "target", "midfi_studio", "拜亚家用暖声 · 宽松耐听"),
    _spec("he6", "HIFIMAN HE-6", "target", "flagship_over_ear", "初代推力怪兽 [停产传奇]", "HIFIMAN HE-6 (6-screw, HIFIMAN FocusPad earpads)", "HIFIMAN HE-6 (6-screw, pleather earpads)", discontinued=True),
    _spec("he560", "HIFIMAN HE560", "target", "midfi_studio", "经典平板 · 宽松自然", "HIFIMAN HE560", "HIFIMAN HE560 (V1)"),
    _spec("ananda", "HIFIMAN Ananda", "target", "flagship_over_ear", "经典平板 · 舒展通透", "HIFIMAN Ananda", "HIFIMAN Ananda (V1)"),
    _spec("ananda_nano", "HIFIMAN Ananda Nano", "target", "flagship_over_ear", "Nano 振膜 · 轻快通透"),
    _spec("arya_stealth", "HIFIMAN Arya Stealth", "target", "flagship_over_ear", "隐形磁体 · 声场与细节", "HIFIMAN Arya Stealth Magnet Version", "HIFIMAN Arya Stealth"),
    _spec("arya_organic", "HIFIMAN Arya Organic", "target", "flagship_over_ear", "有机振膜 · 温润宽松"),
    _spec("he1000stealth", "HIFIMAN HE1000 Stealth", "target", "flagship_over_ear", "HE1000 隐形磁体版"),
    _spec("lcd2", "Audeze LCD-2", "target", "flagship_over_ear", "美式平板传奇 · 厚实低频"),
    _spec("lcd2c", "Audeze LCD-2 Classic", "target", "flagship_over_ear", "LCD-2 Classic · 温厚模拟味"),
    _spec("lcd3", "Audeze LCD-3", "target", "flagship_over_ear", "旗舰平板 · 浓郁高密度"),
    _spec("mm500", "Audeze MM-500", "target", "flagship_over_ear", "专业监听平板 · 精准中性"),
    _spec("focal_clear", "Focal Clear", "target", "flagship_over_ear", "小乌托邦 · 清晰华丽", "Focal Clear", "Focal Clear (Focal Clear Mg earpads)"),
    _spec("focal_elear", "Focal Elear", "target", "flagship_over_ear", "法国动圈 · 动态凌厉"),
    _spec("focal_elegia", "Focal Elegia", "target", "flagship_over_ear", "封闭小乌 · 干净通透"),
    _spec("focal_bathys", "Focal Bathys", "target", "reference_lifestyle", "法国旗舰蓝牙降噪", "Focal Bathys", "Focal Bathys (wireless)"),
    _spec("aeon2_noire", "Dan Clark Audio Aeon 2 Noire", "target", "flagship_over_ear", "封闭平板 · 哈曼向均衡"),
    _spec("dca_expanse", "Dan Clark Audio Expanse", "target", "flagship_over_ear", "开放式旗舰平板", "Dan Clark Audio EXPANSE", "Dan Clark Audio Expanse"),
    _spec("zmf_auteur", "ZMF Auteur", "target", "flagship_over_ear", "手工木碗 · 自然温润", "ZMF Auteur (perforated lambskin Auteur earpads)", "ZMF Auteur Classic (ZMF Auteur perforated lambskin earpads)"),
    _spec("d7000", "Denon AH-D7000", "target", "flagship_over_ear", "天龙木碗传奇 [停产传奇]", "Denon AH-D7000", "Denon AH-D7000 (2012)", discontinued=True),
    _spec("d5000", "Denon AH-D5000", "target", "flagship_over_ear", "天龙木碗经典 [停产传奇]", "Denon AH-D5000", "Denon AH-D5000 (JMoney earpads)", discontinued=True),
    _spec("d7200", "Denon AH-D7200", "target", "flagship_over_ear", "现代天龙木碗 · 温润流行"),
    _spec("thx00", "Fostex TH-X00", "target", "flagship_over_ear", "丰达木碗 · 澎湃低频", "Fostex TH-X00", "Fostex TH-X00 (mahogany)"),
    _spec("t50rp", "Fostex T50RP Mk3", "target", "midfi_studio", "平板改装传奇 · 监听底子", "Fostex T50RP Mk3", "Fostex T50RP"),
    _spec("ad900x", "Audio-Technica ATH-AD900X", "target", "midfi_studio", "铁三角开放空气感"),
    _spec("ad2000x", "Audio-Technica ATH-AD2000X", "target", "flagship_over_ear", "铁三角开放旗舰 · 清亮人声"),
    _spec("m70x", "Audio-Technica ATH-M70x", "target", "midfi_studio", "铁三角专业监听旗舰"),
    _spec("a900x", "Audio-Technica ATH-A900X", "target", "midfi_studio", "铁三角封闭艺术监听"),
    _spec("srh1840", "Shure SRH1840", "target", "midfi_studio", "舒尔开放监听 · 自然均衡"),
    _spec("srh1540", "Shure SRH1540", "target", "flagship_over_ear", "舒尔封闭旗舰 · 温润厚实"),
    _spec("srh840", "Shure SRH840", "target", "midfi_studio", "舒尔经典封闭监听", "Shure SRH840", "Shure SRH840A"),
    _spec("kse1500", "Shure KSE1500", "target", "legend_iem", "舒尔静电入耳旗舰"),
    _spec("bose_qc_ultra", "Bose QuietComfort Ultra", "target", "reference_lifestyle", "Bose 旗舰降噪", "Bose QuietComfort Ultra Headphones", "Bose QuietComfort Ultra (ANC on)"),
    _spec("px8", "Bowers & Wilkins Px8", "target", "reference_lifestyle", "宝华韦健旗舰蓝牙"),
    _spec("airpods_pro1", "Apple AirPods Pro (1st generation)", "target", "reference_lifestyle", "初代 AirPods Pro", "Apple AirPods Pro"),
    _spec("galaxy_buds2pro", "Samsung Galaxy Buds2 Pro", "target", "reference_lifestyle", "哈曼真无线奇迹", "Samsung Galaxy Buds2 Pro (ANC mode)", "Samsung Galaxy Buds2 Pro"),

    # 经典、停产与现代热门入耳 IEM
    _spec("xba_h3", "Sony XBA-H3", "target", "legend_iem", "索尼经典圈铁 · 浑厚低频"),
    _spec("ier_m7", "Sony IER-M7", "target", "legend_iem", "索尼四动铁舞台监听", "Sony IER-M7", "Sony IER-M7 Q"),
    _spec("er2xr", "Etymotic ER2XR", "target", "legend_iem", "小四动圈 · 低频增强版"),
    _spec("er4p", "Etymotic ER4P", "target", "legend_iem", "小四便携经典 [停产传奇]", discontinued=True),
    _spec("se425", "Shure SE425", "target", "legend_iem", "舒尔双动铁 · 人声耐听"),
    _spec("w60", "Westone W60", "target", "legend_iem", "威士顿六动铁 · 温润耐听"),
    _spec("um_pro_50", "Westone UM Pro 50", "target", "legend_iem", "威士顿五动铁舞台监听"),
    _spec("ue_rr", "Ultimate Ears Reference Remastered", "target", "legend_iem", "UE 参考级定制", "Ultimate Ears Reference Remastered", "Ultimate Ears Reference Remastered (CIEM)"),
    _spec("ue18", "Ultimate Ears UE 18+ Pro", "target", "legend_iem", "UE 十八单元定制旗舰", "Ultimate Ears UE18+ (3rd Gen)", "Ultimate Ears UE18+ (2nd Gen)"),
    _spec("mest_mk2", "Unique Melody MEST MkII", "target", "legend_iem", "骨传导神塞二代", "Unique Melody MEST Mk2", "Unique Melody MEST Mk2 (AZLA eartips)"),
    _spec("campfire_ara", "Campfire Audio Ara", "target", "legend_iem", "仙女座家族 · 清透解析"),
    _spec("campfire_vega", "Campfire Audio Vega", "target", "legend_iem", "动圈低频传奇", "Campfire Audio Vega 2020", "Campfire Audio Vega (pre-2020)"),
    _spec("legend_x", "Empire Ears Legend X", "target", "legend_iem", "帝国低频旗舰", "Empire Ears Legend X", "Empire Ears Legend X SE"),
    _spec("legend_evo", "Empire Ears Legend EVO", "target", "legend_iem", "帝国新一代低频旗舰"),
    _spec("ve_phonix", "Vision Ears Phonix", "target", "legend_iem", "德国 VE 旗舰 · 丝滑人声"),
    _spec("fiio_fh7", "FiiO FH7", "target", "legend_iem", "飞傲圈铁经典 · 可换滤网"),
    _spec("fiio_fh9", "FiiO FH9", "target", "legend_iem", "飞傲旗舰圈铁", "FiiO FH9 (black filter)", "FiiO FH9 (green filter)"),
    _spec("fiio_fd5", "FiiO FD5", "target", "legend_iem", "飞傲大动圈 · 澎湃低频"),
    _spec("fiio_fd7", "FiiO FD7", "target", "legend_iem", "飞傲纯铍动圈旗舰"),
    _spec("fiio_fh3", "FiiO FH3", "target", "legend_iem", "飞傲入门圈铁 · 流行爽塞"),
    _spec("blessing2", "Moondrop Blessing 2", "target", "legend_iem", "水月雨圈铁经典"),
    _spec("blessing2_dusk", "Moondrop Blessing 2 Dusk", "target", "legend_iem", "Crinacle 联名 · 低频增强", "Moondrop x Crinacle Blessing2 Dusk"),
    _spec("moondrop_aria", "Moondrop Aria", "target", "legend_iem", "水月雨入门动圈标杆"),
    _spec("moondrop_aria2", "Moondrop Aria 2", "target", "legend_iem", "水月雨 Aria 二代"),
    _spec("starfield", "Moondrop Starfield", "target", "legend_iem", "水月雨星野 · 温润流行"),
    _spec("chu2", "Moondrop Chu II", "target", "legend_iem", "水月雨百元动圈", "Moondrop Chu 2", "Moondrop Chu"),
    _spec("softears_volume", "Softears Volume", "target", "legend_iem", "软耳音量 · 均衡高解析", "SoftEars Volume"),
    _spec("softears_twilight", "Softears Twilight", "target", "legend_iem", "软耳暮光 · 温润动圈", "SoftEars Twilight"),
    _spec("dunu_titan_s", "DUNU Titan S", "target", "legend_iem", "达音科入门金属动圈"),
    _spec("dunu_talos", "DUNU Talos", "target", "legend_iem", "达音科平板圈铁双模式", "DUNU Talos", "DUNU Talos (BA on)"),
    _spec("dunu_davinci", "DUNU DaVinci", "target", "legend_iem", "达音科圈铁 · 温润流行", "DUNU DaVinci", "DUNU x Gizaudio DaVinci"),
    _spec("shuoer_ej07m", "Letshuoer EJ07M", "target", "legend_iem", "铄耳静电圈铁混合", "Shuoer EJ07M", "Shuoer EJ07M Kinda Lava Edition"),
    _spec("dioko", "7Hz Salnotes Dioko", "target", "legend_iem", "7Hz 平板入门"),
    _spec("kiwi_orchestra_lite", "Kiwi Ears Orchestra Lite", "target", "legend_iem", "Kiwi 八动铁入门", "Kiwi Ears Orchestra Lite", "Kiwi Ears Orchestra Lite (CIEM)"),
    _spec("kiwi_cadenza", "Kiwi Ears Cadenza", "target", "legend_iem", "Kiwi 百元动圈"),
    _spec("truthear_pure", "Truthear Pure", "target", "legend_iem", "Truthear 单动圈"),

    # ⚡ 电子乐 / 清亮 U 型精选（参考价位来自用户实测候选清单）
    _spec("edm_zero2", "7Hz Salnotes Zero 2", "target", "legend_iem", "百元干净低频卷王", tags=(EDM_CATEGORY,), price_cny=160, price_note="百元干净低频卷王"),
    _spec("edm_zero_blue2", "Truthear x Crinacle Zero Blue 2", "target", "legend_iem", "独立低音炮 · 清爽中低频", tags=(EDM_CATEGORY,), price_cny=380, price_note="独立低音炮/清爽中低频"),
    _spec("edm_artti_t10", "ARTTI T10", "target", "legend_iem", "平价平板电子乐瞬态怪兽", tags=(EDM_CATEGORY,), price_cny=380, price_note="平价平板电子乐瞬态怪兽"),
    _spec("edm_simgot_ew200", "Simgot Audio EW200", "target", "legend_iem", "兴戈清亮高解析入门", "Simgot Audio EW200", tags=(EDM_CATEGORY,), price_cny=250, price_note="兴戈清亮高解析家族"),
    _spec("edm_simgot_ea500lm", "Simgot Audio EA500LM", "target", "legend_iem", "兴戈可换 nozzle 清亮高解析", "Simgot Audio EA500LM", tags=(EDM_CATEGORY,), price_cny=600, price_note="兴戈清亮高解析家族"),
    _spec("edm_simgot_em6l", "Simgot Audio EM6L", "target", "legend_iem", "兴戈圈铁清亮高解析", tags=(EDM_CATEGORY,), price_cny=750, price_note="兴戈清亮高解析家族"),
    _spec("edm_s12pro", "Letshuoer S12 Pro", "target", "legend_iem", "14.8mm 平板电子乐瞬态神机", "Shuoer S12 Pro", tags=(EDM_CATEGORY,), price_cny=750, price_note="14.8mm 平板/电子乐瞬态神机"),
    _spec("edm_nova", "Truthear Nova", "target", "legend_iem", "200Hz 手术刀洁癖", tags=(EDM_CATEGORY,), price_cny=950, price_note="200Hz 手术刀洁癖/小 Variations"),
    _spec("edm_supermix4", "Simgot Audio SuperMix 4", "target", "legend_iem", "圈铁板压电四混合 U 型神机", tags=(EDM_CATEGORY,), price_cny=950, price_note="圈铁板压电四混合/千元电子乐 U 型神机"),
    _spec("edm_origin", "Tanchjim Origin", "target", "legend_iem", "天使吉米通透清澈标杆", tags=(EDM_CATEGORY,), price_cny=1200, price_note="天使吉米通透清澈标杆"),
    _spec("edm_oxygen", "Tanchjim Oxygen", "target", "legend_iem", "天使吉米经典通透", tags=(EDM_CATEGORY,), price_cny=900, price_note="天使吉米通透清澈标杆"),
    _spec("edm_hana", "Tanchjim Hana", "target", "legend_iem", "天使吉米温润清亮", tags=(EDM_CATEGORY,), price_cny=1000, price_note="天使吉米通透清澈标杆"),
    _spec("edm_chopin", "Binary x Gizaudio Chopin", "target", "legend_iem", "猛极低频 · 零闷糊精致 U 型", "Binary Acoustics x Gizaudio Chopin", tags=(EDM_CATEGORY,), price_cny=1300, price_note="猛极低频/零闷糊精致 U 型"),
    _spec("edm_ft1pro", "FiiO FT1 Pro", "target", "flagship_over_ear", "开放式平板大耳新秀", tags=(EDM_CATEGORY,), price_cny=1300, price_note="开放式平板大耳新秀"),
    _spec("edm_ea1000", "Simgot Audio EA1000", "target", "legend_iem", "紫色动圈高解析清亮标杆", "Simgot Audio EA1000 (black nozzle)", tags=(EDM_CATEGORY,), price_cny=1400, price_note="紫色动圈高解析清亮标杆"),
    _spec("edm_aful_p5", "AFUL Performer 5", "target", "legend_iem", "极致顺滑高分离度", tags=(EDM_CATEGORY,), price_cny=1500, price_note="极致顺滑高分离度"),
    _spec("edm_aful_p8", "AFUL Performer 8", "target", "legend_iem", "旗舰顺滑高分离度", tags=(EDM_CATEGORY,), price_cny=2500, price_note="极致顺滑高分离度"),
    _spec("edm_quintet", "Kiwi Ears Quintet", "target", "legend_iem", "清爽 U 型高解析", tags=(EDM_CATEGORY,), price_cny=1500, price_note="清爽 U 型高解析"),
    _spec("edm_astral", "Kiwi Ears Astral", "target", "legend_iem", "清爽 U 型高解析", tags=(EDM_CATEGORY,), price_cny=2000, price_note="清爽 U 型高解析"),
    _spec("edm_hype4", "ThieAudio Hype 4", "target", "legend_iem", "现代双动圈极低频+清澈中频", "ThieAudio Hype 4", tags=(EDM_CATEGORY,), price_cny=2800, price_note="现代双动圈极低频+清澈中频"),
    _spec("edm_oracle", "ThieAudio Oracle", "target", "legend_iem", "晶莹中高频 · 清澈解析", tags=(EDM_CATEGORY,), price_cny=3500, price_note="现代双动圈极低频+清澈中频"),
    _spec("edm_oracle_mk2", "ThieAudio Oracle MkII", "target", "legend_iem", "Oracle 二代 · 更顺滑", "ThieAudio Oracle MKII", tags=(EDM_CATEGORY,), price_cny=4000, price_note="现代双动圈极低频+清澈中频"),
    _spec("edm_xenns_top", "Xenns Mangird Top", "target", "legend_iem", "极低频猛/高频华丽电子乐神器", tags=(EDM_CATEGORY,), price_cny=3500, price_note="极低频猛/高频华丽电子乐神器"),
    _spec("edm_variations", "Moondrop Variations", "target", "legend_iem", "200Hz 洁癖清亮 U 型静电塞鼻祖", tags=(EDM_CATEGORY,), price_cny=3500, price_note="200Hz 洁癖清亮 U 型静电塞鼻祖"),
    _spec("edm_helios", "Symphonium Helios", "target", "legend_iem", "极度洁癖 U 型电子乐大魔王", "Symphonium Audio Helios", tags=(EDM_CATEGORY,), price_cny=7500, price_note="极度洁癖 U 型电子乐大魔王"),
    _spec("edm_ie800", "Sennheiser IE 800", "target", "legend_iem", "初代陶瓷微动圈 · 对比 IE 800 S [停产传奇]", tags=(EDM_CATEGORY,), discontinued=True),

    # === v1.0 封版：Oriolus 黄鹂全家桶 ===
    _spec("oriolus_mk2", "Oriolus Mk2", "target", "legend_iem", "黑黄鹂 · 经典一圈三铁人声女毒传奇"),
    _spec("oriolus_forsteni", "Oriolus Forsteni", "target", "legend_iem", "灰黄鹂 · 经典一圈两铁"),
    _spec("oriolus_finschi", "Oriolus Finschi", "target", "legend_iem", "水黄鹂 · 一圈一铁经典"),
    _spec("oriolus_mellianus", "Oriolus Mellianus", "target", "legend_iem", "银黄鹂 · 十动铁旗舰"),
    _spec("oriolus_traillii", "Oriolus Traillii", "target", "legend_iem", "朱鹂 · 四万元神坛塞皇"),
    _spec("oriolus_szalayi", "Oriolus Szalayi", "target", "legend_iem", "褐黄鹂 · 圈铁平板三混合"),
    _spec("oriolus_percivali", "Oriolus Percivali", "target", "legend_iem", "白黄鹂 · 静电圈铁"),
    _spec("oriolus_isabellae", "Oriolus Isabellae", "target", "legend_iem", "伊莎贝拉 · 温润人声动圈"),

    # === v1.0 封版：欧美日经典老名宿 ===
    _spec("ue900s", "Ultimate Ears UE900S", "target", "legend_iem", "蓝黑四动铁 · 接替 TF10 经典"),
    _spec("ue_rm", "Ultimate Ears Reference Monitor", "target", "legend_iem", "UERM · 监听经典", "Ultimate Ears Reference Monitor", "Ultimate Ears Reference Monitors"),
    _spec("ath_im02", "Audio-Technica ATH-IM02", "target", "legend_iem", "清亮双动铁 · 女毒老将", tags=(EDM_CATEGORY,)),
    _spec("ath_e70", "Audio-Technica ATH-E70", "target", "legend_iem", "舞台监听三动铁 · 准确耐听"),
    _spec("ie300", "Sennheiser IE 300", "target", "legend_iem", "新生代微动圈 · 宽松流行", "Sennheiser IE 300", "Sennheiser IE 300 (Final Audio Type E eartips)", tags=(EDM_CATEGORY,)),
    _spec("ie400pro", "Sennheiser IE 400 Pro", "target", "legend_iem", "专业舞台监听 · 干净精准"),
    _spec("ie500pro", "Sennheiser IE 500 Pro", "target", "legend_iem", "旗舰舞台监听 · 温润扎实"),
    _spec("xba_n1", "Sony XBA-N1", "target", "legend_iem", "索尼圈铁 · 流行低频"),
    _spec("mdr_7550", "Sony MDR-7550", "target", "legend_iem", "索尼舞台监听 · 均衡耐听"),
    _spec("se315", "Shure SE315", "target", "legend_iem", "舒尔单动铁 · 中频人声"),
    _spec("aonic5", "Shure AONIC 5", "target", "legend_iem", "可换滤网三动铁", "Shure Aonic 5 (default filter)", "Shure Aonic 5 (warm filter)", "Shure Aonic 5 (bright filter)"),
    _spec("final_e3000", "Final Audio E3000", "target", "legend_iem", "温润暖声微动圈"),
    _spec("final_e4000", "Final Audio E4000", "target", "legend_iem", "可换线温润动圈"),
    _spec("final_b1", "Final Audio B1", "target", "legend_iem", "单动铁旗舰 · 清亮高雅", tags=(EDM_CATEGORY,)),
    _spec("final_b3", "Final Audio B3", "target", "legend_iem", "双动铁 · 清亮细腻", "Final Audio B3", "Final Audio B3 (Final Audio Type E eartips)", tags=(EDM_CATEGORY,)),
    _spec("jvc_fdx1", "JVC HA-FDX1", "target", "legend_iem", "可换滤网木振膜 · 清亮解析", "JVC HA-FDX1", "JVC HA-FDX1 (green)", tags=(EDM_CATEGORY,)),

    # === v1.0 封版：FitEar 须山齿研 ===
    _spec("fitear_tg334", "FitEar TG334", "target", "legend_iem", "ToGo 334 · 日系顶级人声毒物"),
    _spec("fitear_mh334", "FitEar MH334", "target", "legend_iem", "须山齿研定制人声经典"),
    _spec("fitear_parterre", "FitEar Parterre", "target", "legend_iem", "清透均衡三单元"),
    _spec("fitear_f111", "FitEar F111", "target", "legend_iem", "单动铁 · 纯净人声"),

    # === v1.0 封版：Noble Audio ===
    _spec("noble_k10", "Noble Audio K10", "target", "legend_iem", "一代十动铁王者", "Noble Audio K10", "Noble Audio K10 Encore"),
    _spec("noble_katana", "Noble Audio Katana", "target", "legend_iem", "武士刀九动铁 · 凌厉解析", tags=(EDM_CATEGORY,)),
    _spec("noble_khan", "Noble Audio Khan", "target", "legend_iem", "可汗压电陶瓷混合 · 高频华丽", tags=(EDM_CATEGORY,)),
    _spec("noble_kublai_khan", "Noble Audio Kublai Khan", "target", "legend_iem", "忽必烈骨传导混合旗舰"),
    _spec("noble_sultan", "Noble Audio Sultan", "target", "legend_iem", "苏丹旗舰 · 温润大气", "Noble Audio Sultan", "Noble Audio Sultan SE"),

    # === v1.0 封版：JH Audio ===
    _spec("jh_layla", "JH Audio Layla", "target", "legend_iem", "蕾拉 12 动铁 · 美式人声", "JH Audio Layla (2 o'clock)", "JH Audio Layla (half bass)", "JH Audio Layla (max)", "JH Audio Layla (min)"),
    _spec("jh_roxanne", "JH Audio Roxanne", "target", "legend_iem", "罗克珊 12 动铁 · 低频可调", "JH Audio Roxanne (2 o'clock)", "JH Audio Roxanne (mid)", "JH Audio Roxanne (max)", "JH Audio Roxanne (min)"),
    _spec("jh_angie", "JH Audio Angie", "target", "legend_iem", "安吉 8 动铁 · 清秀女声", "JH Audio Angie (2 o'clock)", "JH Audio Angie (max)", "JH Audio Angie (min)"),

    # === v1.0 封版：德国 InEar / 日本 Acoustune / Audeze 平板塞 ===
    _spec("inear_pp8", "InEar ProPhile 8", "target", "legend_iem", "德国八动铁监听标杆", "InEar ProPhile-8", "InEar ProPhile-8 (bass)"),
    _spec("inear_sd2", "InEar StageDiver SD2", "target", "legend_iem", "德国舞台监听双单元", "InEar StageDiver SD2"),
    _spec("acoustune_hs1670", "Acoustune HS1670SS", "target", "legend_iem", "金属腔体动圈 · 清亮凌厉", "Acoustune HS1670", tags=(EDM_CATEGORY,)),
    _spec("acoustune_hs1650", "Acoustune HS1650", "target", "legend_iem", "金属腔体动圈经典"),
    _spec("acoustune_hs1551", "Acoustune HS1551", "target", "legend_iem", "黄铜腔体 · 温润动圈"),
    _spec("audeze_lcd_i4", "Audeze LCD-i4", "target", "legend_iem", "开放式平板入耳怪兽"),

    # === v1.0 封版：当代超旗舰神塞 ===
    _spec("elysian_annihilator", "Elysian Annihilator", "target", "legend_iem", "湮灭者 · 极高频空气感天花板", "Elysian Annihilator (2023)", "Elysian Annihilator (2021)", "Elysian Annihilator (pre-2021)", tags=(EDM_CATEGORY,)),
    _spec("elysian_diva", "Elysian Diva", "target", "legend_iem", "女武神 · 低频可调女毒", "Elysian Diva (half bass)", "Elysian Diva (max bass)", "Elysian Diva (min bass)", tags=(EDM_CATEGORY,)),
    _spec("64a_nio", "64 Audio Nio", "target", "legend_iem", "一圈六铁混合 · 温润旗舰", "64 Audio Nio (m15 Apex module)", "64 Audio Nio (m20 Apex module)", "64 Audio Nio (m12 Apex module)"),
    _spec("64a_tia_trio", "64 Audio Tia Trio", "target", "legend_iem", "tia 三混合 · 开阔声场"),
    _spec("64a_volur", "64 Audio Volur", "target", "legend_iem", "双动圈七铁 · 澎湃现代", "64 Audio Volur", "64 Audio Volur (m15 Apex module)", tags=(EDM_CATEGORY,)),
    _spec("ee_valkyrie", "Empire Ears Valkyrie", "target", "legend_iem", "帝国女武神 · 低频能量", "Empire Ears Valkyrie", "Empire Ears Valkyrie MKII", tags=(EDM_CATEGORY,)),
    _spec("ee_hero", "Empire Ears Hero", "target", "legend_iem", "帝国英雄 · 流行能量"),
    _spec("um_mest", "Unique Melody MEST", "target", "legend_iem", "初代骨传导混合 · 声场立体", "Unique Melody MEST"),
    _spec("um_mest_mk3", "Unique Melody MEST MkIII", "target", "legend_iem", "三代骨传导旗舰", "Unique Melody MEST mk3"),
    _spec("um_miracle_v2", "Unique Melody Miracle V2", "target", "legend_iem", "经典定制多动铁"),
    _spec("dita_project_m", "DITA Project M", "target", "legend_iem", "单动圈 · 清亮现代", "Dita Audio Project M", tags=(EDM_CATEGORY,)),
    _spec("dita_dream_xls", "DITA Dream XLS", "target", "legend_iem", "旗舰单动圈 · 丝滑华丽", "Dita Audio Dream XLS"),
    _spec("symphonium_meteor", "Symphonium Meteor", "target", "legend_iem", "四动铁 · 温润低频", "Symphonium Audio Meteor", tags=(EDM_CATEGORY,)),
    _spec("fatfreq_maestro_mini", "FatFreq Maestro Mini", "target", "legend_iem", "低音核弹传奇", "Fatfreq Maestro Mini", tags=(EDM_CATEGORY,)),

    # === v1.0 封版：当代高口碑纯有线性价比 ===
    _spec("dunu_falcon_ultra", "DUNU Falcon Ultra", "target", "legend_iem", "达音科隼 Ultra · 可换嘴动圈", "DUNU Falcon Ultra"),
    _spec("dunu_kima", "DUNU Kima", "target", "legend_iem", "达音科入门动圈 · 温润"),
    _spec("kiwi_ke4", "Kiwi Ears KE4", "target", "legend_iem", "New Meta 倾斜扩散场标杆", tags=(EDM_CATEGORY,)),
    _spec("kiwi_quartet", "Kiwi Ears Quartet", "target", "legend_iem", "四单元可调 · 清爽 U 型", "Kiwi Ears Quartet (off-off)", "Kiwi Ears Quartet (on-on)", tags=(EDM_CATEGORY,)),
    _spec("kiwi_melody", "Kiwi Ears Melody", "target", "legend_iem", "平板入耳 · 清爽高解析", tags=(EDM_CATEGORY,)),
    _spec("aful_explorer", "AFUL Explorer", "target", "legend_iem", "一圈三铁 · 顺滑均衡"),
    _spec("aful_magicone", "AFUL MagicOne", "target", "legend_iem", "神奇全频单动铁", "AFUL Acoustics MagicOne", "AFUL MagicOne (foam eartips)"),
    _spec("simgot_ew300", "Simgot Audio EW300", "target", "legend_iem", "十周年圈铁板 · 清亮高解析", tags=(EDM_CATEGORY,)),
    _spec("simgot_ea500", "Simgot Audio EA500", "target", "legend_iem", "可换嘴清亮动圈", "Simgot Audio EA500", tags=(EDM_CATEGORY,)),
    _spec("moondrop_may", "Moondrop May", "target", "legend_iem", "DSP 可调 · 干净现代", "Moondrop May", "Moondrop May (3.5 mm)", tags=(EDM_CATEGORY,)),
    _spec("moondrop_chu", "Moondrop Chu", "target", "legend_iem", "百元干净动圈鼻祖", tags=(EDM_CATEGORY,)),
    _spec("moondrop_lan", "Moondrop LAN", "target", "legend_iem", "清亮入门动圈", tags=(EDM_CATEGORY,)),
    _spec("moondrop_aria_snow", "Moondrop Aria Snow Edition", "target", "legend_iem", "雪月 · 清透人声"),
    _spec("tanchjim_zero", "Tanchjim Zero", "target", "legend_iem", "天使吉米百元通透", tags=(EDM_CATEGORY,)),
    _spec("tanchjim_ola", "Tanchjim Ola", "target", "legend_iem", "天使吉米清亮均衡", "Tanchjim Ola", "Tanchjim Ola (no filter)", tags=(EDM_CATEGORY,)),
    _spec("tanchjim_kara", "Tanchjim Kara", "target", "legend_iem", "天使吉米温和通透", tags=(EDM_CATEGORY,)),
    _spec("tanchjim_darling", "Tanchjim Darling", "target", "legend_iem", "天使吉米旗舰动圈"),
    _spec("tangzu_waner_sg", "TANGZU Wan'er S.G.", "target", "legend_iem", "唐族上官婉儿 · 人声甜润", "TANGZU Wan'er S.G"),
    _spec("truthear_hola", "Truthear Hola", "target", "legend_iem", "温润入门动圈"),
    _spec("truthear_gate", "Truthear Gate", "target", "legend_iem", "清亮入门 · 干净均衡", tags=(EDM_CATEGORY,)),
    _spec("thie_prestige_ltd", "ThieAudio Prestige LTD", "target", "legend_iem", "十三单元旗舰 · 华丽解析", tags=(EDM_CATEGORY,)),
    _spec("thie_clairvoyance", "ThieAudio Clairvoyance", "target", "legend_iem", "圈铁静 · 温润均衡", tags=(EDM_CATEGORY,)),
    _spec("thie_hype2", "ThieAudio Hype 2", "target", "legend_iem", "双动圈 · 澎湃流行", tags=(EDM_CATEGORY,)),
    _spec("xenns_tea2", "Xenns Mangird Tea 2", "target", "legend_iem", "圈铁 · 温润耐听", "Xenns Mangird Tea2"),
    _spec("letshuoer_cadenza4", "Letshuoer Cadenza 4", "target", "legend_iem", "四单元 · 均衡顺滑", "Shuoer Cadenza 4", tags=(EDM_CATEGORY,)),
    _spec("letshuoer_s08", "Letshuoer S08", "target", "legend_iem", "平板入耳 · 清爽瞬态", "Shuoer S08", tags=(EDM_CATEGORY,)),
    _spec("letshuoer_s15", "Letshuoer S15", "target", "legend_iem", "平板入耳 · 宽松细腻", "Shuoer S15", tags=(EDM_CATEGORY,)),
    _spec("7hz_legato", "7Hz Legato", "target", "legend_iem", "双动圈 · 温暖氛围"),
    _spec("7hz_sonus", "7Hz Sonus", "target", "legend_iem", "清亮均衡入门", tags=(EDM_CATEGORY,)),
    _spec("seeaudio_yume", "SeeAudio Yume", "target", "legend_iem", "清透人声二次元", tags=(EDM_CATEGORY,)),
    _spec("seeaudio_bravery", "SeeAudio Bravery", "target", "legend_iem", "清亮双动铁", tags=(EDM_CATEGORY,)),
    _spec("fiio_fd15", "FiiO FD15", "target", "legend_iem", "大动圈 · 澎湃清亮", tags=(EDM_CATEGORY,)),
    _spec("kz_zsn_pro", "KZ ZSN Pro", "target", "legend_iem", "百元圈铁 · V 型爽塞", tags=(EDM_CATEGORY,)),

    # 需求清单内、AutoEq 官方索引确无实测的型号：仅登记为未命中，绝不生成数据。
    _spec("ath_im04", "Audio-Technica ATH-IM04", "target", "legend_iem", "老烧经典四动铁"),
    _spec("ie100pro", "Sennheiser IE 100 Pro", "target", "legend_iem", "入门专业监听动圈"),
    _spec("mdr_ex650", "Sony MDR-EX650", "target", "legend_iem", "索尼入门动圈经典"),
    _spec("westone_mach60", "Westone Mach 60", "target", "legend_iem", "威士顿 MACH 系列六单元"),
    _spec("fiio_jd7", "FiiO JD7", "target", "legend_iem", "飞傲入门动圈"),
    _spec("subtonic_storm", "Subtonic Storm", "target", "legend_iem", "当代超旗舰神塞"),

    # === v1.0 封版：纯有线头戴大耳名门遗珠 ===
    _spec("hd820", "Sennheiser HD 820", "target", "flagship_over_ear", "封闭式玻璃壳旗舰 · 宽阔低频"),
    _spec("hd700", "Sennheiser HD 700", "target", "flagship_over_ear", "停产经典次旗舰 · 开阔清亮 [停产传奇]", "Sennheiser HD 700", discontinued=True),
    _spec("hd620s", "Sennheiser HD 620S", "target", "midfi_studio", "封闭监听 · 现代均衡"),
    _spec("hd598", "Sennheiser HD 598", "target", "midfi_studio", "老烧米色初恋经典 [停产传奇]", "Sennheiser HD 598", discontinued=True),
    _spec("he500", "HIFIMAN HE-500", "target", "flagship_over_ear", "浓厚经典老平板 [停产传奇]", "HIFIMAN HE-500", "HIFIMAN HE-500 (FocusPad-A)", discontinued=True),
    _spec("he400i", "HIFIMAN HE-400i", "target", "midfi_studio", "经典入门平板 · 宽松自然", "HIFIMAN HE400i", "HIFIMAN HE400i (2020)", "HIFIMAN HE400i (2016)"),
    _spec("lcd_xc", "Audeze LCD-XC", "target", "flagship_over_ear", "封闭平板监听旗舰", "Audeze LCD-XC"),
    _spec("mm100", "Audeze MM-100", "target", "midfi_studio", "MM 系列入门监听平板"),
    _spec("meze_99_classics", "Meze 99 Classics", "target", "midfi_studio", "胡桃木碗暖声传奇", "Meze 99 Classics"),
    _spec("meze_liric", "Meze Liric", "target", "flagship_over_ear", "便携封闭旗舰平板"),
    _spec("zmf_caldera", "ZMF Caldera", "target", "flagship_over_ear", "木碗平板天花板", "ZMF Caldera (lambskin earpads)", "ZMF Caldera (cowhide earpads)", "ZMF Caldera (suede earpads)"),
    _spec("zmf_aeolus", "ZMF Aeolus", "target", "flagship_over_ear", "手工木碗暖声", "ZMF Aeolus"),
    _spec("zmf_atticus", "ZMF Atticus", "target", "flagship_over_ear", "封闭木碗 · 浓郁氛围", "ZMF Atticus"),
    _spec("utopia_2022", "Focal Utopia 2022", "target", "flagship_over_ear", "新款大乌 · 铍振膜进化"),
    _spec("focal_radiance", "Focal Radiance", "target", "flagship_over_ear", "封闭宾利联名 · 温润低频"),
    _spec("focal_azurys", "Focal Azurys", "target", "midfi_studio", "法国封闭便携新作"),
    _spec("focal_hadenys", "Focal Hadenys", "target", "midfi_studio", "法国开放家用新作"),
    _spec("ndh20", "Neumann NDH 20", "target", "midfi_studio", "诺音曼封闭监听", "Neumann NDH20"),
    _spec("ndh30", "Neumann NDH 30", "target", "midfi_studio", "诺音曼开放监听", "Neumann NDH30"),
    _spec("austrian_hix65", "Austrian Audio Hi-X65", "target", "midfi_studio", "原 AKG 团队开放监听"),
    _spec("austrian_hix55", "Austrian Audio Hi-X55", "target", "midfi_studio", "原 AKG 团队封闭监听"),
    _spec("heddphone", "HEDDphone", "target", "flagship_over_ear", "德国 AMT 气动振膜怪兽", "HEDD HEDDphone", "HEDD Heddphone 2"),
    _spec("raal_sr1a", "RAAL-requisite SR1a", "target", "flagship_over_ear", "铝带开放耳畔音箱怪兽", "RAAL SR1a", "RAAL SR1a (ear contact, OBC off)"),
    _spec("ultrasone_ed8", "Ultrasone Edition 8", "target", "flagship_over_ear", "德国极致便携传奇"),
    _spec("dt880_600", "Beyerdynamic DT 880 (600 Ohm)", "target", "midfi_studio", "600 欧高阻神话", "Beyerdynamic DT 880 (600 Ohm)", "Beyerdynamic DT 880 Edition (600 Ohm)"),
    _spec("t5_3rd", "Beyerdynamic T5 (3rd Generation)", "target", "flagship_over_ear", "三代封闭特斯拉", "Beyerdynamic T5 (3rd Gen)"),
    _spec("k872", "AKG K872", "target", "flagship_over_ear", "AKG 封闭旗舰 · 通透解析"),
    _spec("k7xx", "AKG K7XX", "target", "midfi_studio", "Massdrop 经典开放 · 宽阔声场"),
    _spec("k361", "AKG K361", "target", "midfi_studio", "轻量封闭监听 · 干净均衡"),
    _spec("k271mk2", "AKG K271 MkII", "target", "midfi_studio", "经典封闭监听", "AKG K271 MKII"),
    _spec("shp9500", "Philips SHP9500", "target", "midfi_studio", "三百元开放大耳永恒之王"),
    _spec("shp9600", "Philips SHP9600", "target", "midfi_studio", "飞利浦开放升级款"),
    _spec("fidelio_x3", "Philips Fidelio X3", "target", "midfi_studio", "荷兰开放旗舰 · 宽松大气"),
    _spec("m40x", "Audio-Technica ATH-M40x", "target", "midfi_studio", "入门监听标杆"),
    _spec("ad700x", "Audio-Technica ATH-AD700X", "target", "midfi_studio", "开放空气感入门", "Audio-Technica ATH-AD700X"),
    _spec("w1000x", "Audio-Technica ATH-W1000X", "target", "flagship_over_ear", "经典老木碗女毒"),
    _spec("fiio_ft1", "FiiO FT1", "target", "midfi_studio", "封闭胡桃木动圈卷王"),
    _spec("fiio_ft3", "FiiO FT3", "target", "midfi_studio", "飞傲大动圈开放", "FiiO FT3 (pleather earpads)", "FiiO FT3 (suede earpads)"),
    _spec("fiio_ft5", "FiiO FT5", "target", "midfi_studio", "飞傲平板大耳", "FiiO FT5 (pleather earpads)", "FiiO FT5 (suede earpads)"),
    _spec("moondrop_para", "Moondrop Para", "target", "midfi_studio", "水月雨乐园大平板", "Moondrop Para"),
    _spec("moondrop_venus", "Moondrop Venus", "target", "flagship_over_ear", "水月雨启明星平板"),
    _spec("grado_hemp", "Grado Hemp", "target", "midfi_studio", "大麻木传奇 · 热情摇滚"),
    _spec("grado_sr60e", "Grado SR60e", "target", "midfi_studio", "歌德入门传奇", "Grado SR60e", "Grado SR60x"),
    _spec("sony_mdr_v6", "Sony MDR-V6", "target", "midfi_studio", "录音棚老鼻祖", "Sony MDR-V6"),
    _spec("koss_kph30i", "Koss KPH30i", "target", "midfi_studio", "美国平民传奇小头戴"),

    # 需求清单内、AutoEq 官方索引确无实测的型号：仅登记为未命中，绝不生成数据。
    _spec("ath_wp900", "Audio-Technica ATH-WP900", "target", "flagship_over_ear", "枫木便携封闭旗舰"),
    _spec("grado_gs1000e", "Grado GS1000e", "target", "flagship_over_ear", "歌德大型木碗旗舰"),
    _spec("ollo_s4x", "Ollo Audio S4X", "target", "midfi_studio", "斯洛文尼亚参考监听"),
]


def _get(url: str, timeout: int = 45) -> str:
    with requests.Session() as session:
        session.trust_env = True
        response = session.get(
            url,
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        )
    response.raise_for_status()
    response.encoding = "utf-8"
    return response.text


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def parse_index(markdown: str, base_url: str = INDEX_URL) -> list[dict[str, str]]:
    """Parse bullet-list model links; INDEX.md appends " by source" text."""
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for line in markdown.splitlines():
        # 贪婪匹配到行尾最后一个 ")"，避免型号中的括号截断官方路径。
        match = re.match(r"^\s*-\s+\[([^]]+)]\((\./.+)\)(?:\s+by\s+.*)?$", line)
        if not match:
            continue
        name, href = match.group(1).strip(), match.group(2).strip()
        if not href.startswith("./") or href.lower().endswith((".md", ".txt", ".csv")):
            continue
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        entries.append({
            "name": name,
            "path": href[2:],
            "url": urljoin(base_url, href + "/" + quote(name) + "%20ParametricEQ.txt"),
        })
    return entries


def fetch_index(refresh: bool = False) -> list[dict[str, str]]:
    if INDEX_PATH.exists() and not refresh:
        payload = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
        return payload["entries"] if isinstance(payload, dict) else payload
    merged: dict[str, dict[str, str]] = {}
    # README 是官方推荐结果；INDEX 只补充未收录型号，避免同一型号重复。
    for filename in ("README.md", "INDEX.md"):
        url = INDEX_URLS[filename]
        for entry in parse_index(_get(url), base_url=url):
            merged.setdefault(entry["name"].casefold(), entry)
    entries = list(merged.values())
    if len(entries) < 1000:
        raise RuntimeError(f"AutoEq 索引解析异常：仅得到 {len(entries)} 条，已拒绝写入缓存")
    _write_json(INDEX_PATH, {
        "source": list(INDEX_URLS.values()),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "count": len(entries),
        "entries": entries,
    })
    return entries


def search_index(query: str, limit: int = 30) -> list[dict[str, str]]:
    entries = fetch_index()
    if not query.strip():
        return []
    terms = query.casefold().split()
    exact = [e for e in entries if query.casefold() == e["name"].casefold()]
    matches = [e for e in entries if e not in exact and all(t in e["name"].casefold() for t in terms)]
    return (exact + matches)[: max(1, min(limit, 100))]


def download_text(url: str) -> str:
    text = _get(url)
    if "Preamp:" not in text or not re.search(r"^Filter\s+\d+:", text, re.MULTILINE):
        raise ValueError("下载内容不是有效的 AutoEq ParametricEQ.txt，已拒绝缓存")
    return text


def preset_by_name(name: str) -> dict[str, str]:
    for entry in fetch_index():
        if entry["name"].casefold() == name.casefold():
            return entry
    raise KeyError(f"AutoEq 索引中不存在：{name}")


def _normalized_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def resolve_entry(entries: list[dict[str, str]], spec: dict[str, Any]) -> dict[str, str] | None:
    """Resolve exact preferred variants, then conservative fuzzy standard models."""
    by_name = {entry["name"].casefold(): entry for entry in entries}
    for candidate in spec["candidates"]:
        entry = by_name.get(candidate.casefold())
        if entry:
            return entry

    query = _normalized_name(spec["candidates"][0])
    accessory = re.compile(r"earpads|eartips|sample|serial|worn|balanced|removed|mod\b", re.I)
    related = [
        entry for entry in entries
        if query in _normalized_name(entry["name"]) and not accessory.search(entry["name"])
    ]
    if not related:
        # Never replace a missing new model with a similar-looking older model.
        return None

    def score(entry: dict[str, str]) -> float:
        name = entry["name"]
        normalized = _normalized_name(name)
        value = difflib.SequenceMatcher(None, query, normalized).ratio()
        if normalized.startswith(query):
            value += 0.35
        if re.search(r"earpads|eartips|sample|serial|worn|balanced|removed|mod\b", name, re.I):
            value -= 0.3
        return value

    return max(related, key=score)


def build_bundle() -> dict[str, Any]:
    entries = fetch_index()
    presets: list[dict[str, Any]] = []
    missing: list[str] = []
    for spec in BUNDLED:
        base = {key: value for key, value in spec.items() if key not in {"candidates", "price_note"}}
        if spec["id"] in {"flat", "harman"}:
            base.update({"neutral": True, "text": "", "sha256": None})
            presets.append(base)
            continue
        entry = resolve_entry(entries, spec)
        if not entry:
            missing.append(spec["name"])
            print(f"[未命中] {spec['name']}", file=sys.stderr, flush=True)
            continue
        try:
            text = download_text(entry["url"])
        except (requests.RequestException, OSError, ValueError) as exc:
            missing.append(f"{spec['name']}（{exc}）")
            print(f"[拉取失败，已跳过] {spec['name']}: {exc}", file=sys.stderr, flush=True)
            continue
        base.update({
            "name": entry["name"],
            "requested_name": spec["name"],
            "autoeq_name": entry["name"],
            "neutral": False,
            "source_url": entry["url"],
            "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        })
        presets.append(base)
        print(f"[真实 AutoEq] {spec['id']}: {entry['name']}", flush=True)
    payload = {
        "source": "https://github.com/jaakkopasanen/AutoEq",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "requested_count": len(BUNDLED),
        "missing": missing,
        "presets": presets,
    }
    _write_json(BUNDLE_PATH, payload)
    print(f"\n完成：成功保存 {len(presets)} 个预设（含 Flat/Harman 中性模式），未命中/失败 {len(missing)} 个。", flush=True)
    if missing:
        print("跳过清单：\n- " + "\n- ".join(missing), file=sys.stderr, flush=True)
    return payload


def _spec_metadata(spec: dict[str, Any], entry: dict[str, str], text: str) -> dict[str, Any]:
    """Build one persisted preset without inventing any measured values."""
    item = {
        key: value for key, value in spec.items()
        if key not in {"candidates", "price_note"} and not (key == "tags" and not value)
    }
    item.update({
        "name": spec["name"],
        "requested_name": spec["name"],
        "autoeq_name": entry["name"],
        "neutral": False,
        "source_url": entry["url"],
        "text": text,
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    })
    return item


def update_bundle(
    specs: list[dict[str, Any]] | None = None,
    entries: list[dict[str, str]] | None = None,
    refresh_index: bool = False,
) -> dict[str, Any]:
    """Incrementally merge real AutoEq measurements, never dropping old rows."""
    specs = specs or BUNDLED
    entries = entries or fetch_index(refresh=refresh_index)
    if BUNDLE_PATH.exists():
        payload = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    else:
        payload = {"presets": []}
    existing = list(payload.get("presets", []))
    by_id = {item["id"]: item for item in existing}
    before_targets = sum(item.get("role") == "target" for item in existing)
    before_sources = sum(item.get("role") == "source" for item in existing)

    updates: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    added: list[str] = []
    refreshed: list[str] = []
    retained: list[str] = []
    for spec in specs:
        if spec["id"] in {"flat", "harman"}:
            old = by_id.get(spec["id"], {})
            item = {
                key: value for key, value in spec.items()
                if key not in {"candidates", "price_note"} and not (key == "tags" and not value)
            }
            item.update({
                "name": old.get("name", spec["name"]),
                "requested_name": spec["name"],
                "neutral": True, "text": "", "sha256": None,
            })
            if "price_cny" in old:
                item["price_cny"] = old["price_cny"]
            updates[spec["id"]] = item
            continue
        entry = resolve_entry(entries, spec)
        if not entry:
            missing.append(spec["name"])
            print(f"[未命中] {spec['name']}", file=sys.stderr, flush=True)
            continue
        old = by_id.get(spec["id"])
        if old and old.get("text") and old.get("autoeq_name") == entry["name"]:
            text = old["text"]
            retained.append(spec["id"])
        else:
            try:
                text = download_text(entry["url"])
            except (requests.RequestException, OSError, ValueError) as exc:
                missing.append(f"{spec['name']}（{exc}）")
                print(f"[拉取失败，保留旧数据] {spec['name']}: {exc}", file=sys.stderr, flush=True)
                continue
            (refreshed if old else added).append(spec["id"])
        item = _spec_metadata(spec, entry, text)
        if old:
            item["name"] = old.get("name", spec["name"])
            if "price_cny" not in item and "price_cny" in old:
                item["price_cny"] = old["price_cny"]
        updates[spec["id"]] = item
        print(f"[真实 AutoEq] {spec['id']}: {entry['name']}", flush=True)

    merged = [updates.get(item["id"], item) for item in existing]
    known = {item["id"] for item in existing}
    merged.extend(item for key, item in updates.items() if key not in known)
    # 去重并保留原始顺序：同一 id 只允许出现一次。
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in merged:
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        deduped.append(item)
    merged = deduped

    targets = [item for item in merged if item.get("role") == "target"]
    sources = [item for item in merged if item.get("role") == "source"]
    edm = [item for item in targets if EDM_CATEGORY in item.get("tags", [])]
    payload.update({
        "source": "https://github.com/jaakkopasanen/AutoEq",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "requested_count": len(specs),
        "missing": missing,
        "presets": merged,
    })
    _write_json(BUNDLE_PATH, payload)

    print("\n=== 源耳机核查 ===", flush=True)
    for source_id in MY_SOURCE_IDS:
        item = next((row for row in sources if row["id"] == source_id), None)
        if item and item.get("text"):
            print(f"[已命中] {source_id}: {item['name']} ← {item.get('autoeq_name', '')}", flush=True)
        else:
            print(f"[未命中] {source_id}", file=sys.stderr, flush=True)
    print("\n=== 目标库统计 ===", flush=True)
    print(
        f"更新前：目标 {before_targets} 款 / 源 {before_sources} 款；"
        f"更新后：目标 {len(targets)} 款 / 源 {len(sources)} 款 / 总计 {len(merged)} 款",
        flush=True,
    )
    print(f"新增 {len(added)} 款，刷新 {len(refreshed)} 款，复用已有实测 {len(retained)} 款。", flush=True)
    print(f"\n=== ⚡ 电子乐 / 清亮 U 型精选（{len(edm)} 款）===", flush=True)
    for item in edm:
        price = f" · 参考价 ¥{item['price_cny']}" if item.get("price_cny") else ""
        print(f"- {item['name']} ({item.get('category')}){price}", flush=True)
    if missing:
        print("\n未命中/失败清单：\n- " + "\n- ".join(missing), file=sys.stderr, flush=True)
    return payload


def normalize_peq_text(text: str) -> str:
    """Normalize Equalizer APO and common Squiglink/autoeq.app PEQ text.

    Only user-provided values are reformatted; no filter or response is invented.
    Compact rows use the common `PK, frequency, gain, Q` ordering.
    """
    if re.search(r"^Filter\s+\d+:\s+ON\s+(PK|LSC|HSC|LS|HS)\s+", text, re.I | re.M):
        return text if re.search(r"^Preamp:", text, re.I | re.M) else "Preamp: 0 dB\n" + text
    converted: list[str] = []
    kinds = {
        "PK": "PK", "PEAKING": "PK", "LSC": "LSC", "LS": "LSC",
        "LOWSHELF": "LSC", "HSC": "HSC", "HS": "HSC", "HIGHSHELF": "HSC",
    }
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "//")) or line.casefold().startswith("preamp"):
            continue
        match = re.match(
            r"^(PK|PEAKING|LSC|HSC|LS|HS|LOW\s*SHELF|HIGH\s*SHELF)[,\s]+"
            r"([\d.]+)[,\s]+([+-]?[\d.]+)[,\s]+([\d.]+)$",
            line, re.I,
        )
        if not match:
            continue
        kind, fc, gain, q = match.groups()
        normalized_kind = kinds[re.sub(r"\s+", "", kind).upper()]
        converted.append(
            f"Filter {len(converted) + 1}: ON {normalized_kind} Fc {float(fc):g} Hz "
            f"Gain {float(gain):g} dB Q {float(q):g}"
        )
    if not converted:
        raise ValueError("未识别到有效 PEQ。支持 Equalizer APO，以及 PK/LSC/HSC, Fc, Gain, Q 文本行")
    return "Preamp: 0 dB\n" + "\n".join(converted) + "\n"


def import_source(name: str, text: str, source_type: str = "unknown") -> dict[str, Any]:
    text = normalize_peq_text(text)
    sources: list[dict[str, Any]] = []
    if CUSTOM_SOURCES_PATH.exists():
        sources = json.loads(CUSTOM_SOURCES_PATH.read_text(encoding="utf-8")).get("presets", [])
    preset_id = "custom_source_" + hashlib.sha1(name.encode()).hexdigest()[:12]
    item = {
        "id": preset_id, "name": name, "role": "source", "category": "source",
        "source_type": source_type, "style": "外部 PEQ · 自定义源耳机",
        "neutral": False, "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    sources = [preset for preset in sources if preset["id"] != preset_id] + [item]
    _write_json(CUSTOM_SOURCES_PATH, {"presets": sources})
    return item


def import_preset(name: str, text: str, role: str = "target") -> dict[str, Any]:
    text = normalize_peq_text(text)
    custom = []
    if CUSTOM_PATH.exists():
        custom = json.loads(CUSTOM_PATH.read_text(encoding="utf-8")).get("presets", [])
    preset_id = "custom_" + hashlib.sha1(name.encode()).hexdigest()[:12]
    item = {
        "id": preset_id, "name": name, "role": role,
        "category": "source" if role == "source" else "custom",
        "style": "手动导入 AutoEq · 自定义博物馆",
        "neutral": False, "text": text, "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }
    custom = [p for p in custom if p["id"] != preset_id] + [item]
    _write_json(CUSTOM_PATH, {"presets": custom})
    return item


def main() -> int:
    parser = argparse.ArgumentParser(description="下载并缓存 jaakkopasanen/AutoEq 真实数据")
    parser.add_argument("--refresh", action="store_true", help="强制刷新 6000+ 耳机索引")
    parser.add_argument("--bundle", action="store_true", help="生成旗舰预装包")
    parser.add_argument("--update", action="store_true", help="增量补齐预装库（保留既有条目）")
    parser.add_argument("--search", help="搜索耳机")
    parser.add_argument("--import-file", type=Path, help="手动导入 ParametricEQ.txt")
    parser.add_argument("--name", help="手动导入的耳机名称")
    args = parser.parse_args()
    try:
        if args.import_file:
            if not args.name:
                parser.error("--import-file 需要同时提供 --name")
            item = import_preset(args.name, args.import_file.read_text(encoding="utf-8"))
            print(json.dumps(item, ensure_ascii=False, indent=2))
            return 0
        entries = fetch_index(refresh=args.refresh or not INDEX_PATH.exists())
        print(f"AutoEq 索引：{len(entries)} 个型号")
        if args.search:
            print(json.dumps(search_index(args.search), ensure_ascii=False, indent=2))
        if args.bundle:
            build_bundle()
            print(f"预装包已写入：{BUNDLE_PATH}")
        if args.update:
            update_bundle(refresh_index=args.refresh)
            print(f"预装包已增量写入：{BUNDLE_PATH}")
        return 0
    except (requests.RequestException, OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f"错误：{exc}\n请检查网络/代理（HTTPS_PROXY），或使用 --import-file 手动导入。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
