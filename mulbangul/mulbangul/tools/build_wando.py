"""공공데이터 CSV 3개 → static/index.html 안의 DATA
사용법: python tools/build_wando.py 먹는물_정수장.csv 구경별_요금정보.csv
새 파일을 받으면 다시 실행하고 저장소에 올리면 돼요. (추가 설치 없음)"""
import csv, json, re, sys
from pathlib import Path


def read(path):
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp949")
    return list(csv.DictReader(text.splitlines()))


# 먹는물 수질기준 가운데 자료에 있는 항목 (최솟값, 최댓값)
LIMITS = {"탁도": (0, 0.5), "잔류염소": (0, 4.0), "수소이온농도": (5.8, 8.5), "일반세균": (0, 100), "총트리할로메탄": (0, 0.1), "할로아세틱에시드": (0, 0.1),
          "클로로포름": (0, 0.08), "클로랄하이드레이트": (0, 0.03), "브롬산염": (0, 0.01), "납": (0, 0.01), "비소": (0, 0.01), "질산성질소": (0, 10),
          "철": (0, 0.3), "망간": (0, 0.05), "알루미늄": (0, 0.2), "색도": (0, 5), "염소이온": (0, 250), "증발잔류물": (0, 500), "동": (0, 1), "아연": (0, 3)}
# 정수장 → 읍·면. 근거: 2019 완도군 자료의 정수장 주소. 노화읍 본섬이 보길 수원지를 함께 쓰는 것은 언론 보도 기준.
TOWNS = {"대야": ["완도읍"], "척치": ["금일읍"], "용항": ["금일읍"], "보길": ["보길면", "노화읍"], "넙도": ["노화읍"], "약산": ["약산면"], "청산": ["청산면"], "소안": ["소안면"], "금당": ["금당면"], "생일": ["생일면"]}


def main(monthly, tariff):
    plants = {}
    for r in read(monthly):
        if not r["수도사업자"].endswith("완도군"):
            continue
        n = r["시설명"]
        p = plants.setdefault(n, {"name": n, "towns": TOWNS[n], "months": []})
        bad = [k for k, (lo, hi) in LIMITS.items() if r[k] != "" and not lo <= float(r[k]) <= hi]
        bad += [k for k in ("총대장균군", "대장균_분원성대장균군") if r[k] != "불검출"] + [k for k in ("냄새", "맛") if r[k] != "적합"]
        p["months"].append({"ym": r["검사연월"], "date": r["채수일자"], "tb": float(r["탁도"]), "cl": float(r["잔류염소"]), "ph": float(r["수소이온농도"]), "bad": bad})
    for p in plants.values():
        p["months"].sort(key=lambda m: m["ym"])
    months = [[m["ym"] for m in p["months"]] for p in plants.values()]
    if len(plants) != 10 or any(len(x) != 12 for x in months):
        sys.exit("정수장 10곳 × 12달이 아니에요. 파일을 확인해 주세요.")
    data = {"p": [[k, TOWNS[k], [[m["tb"], m["cl"], m["ph"]] for m in plants[k]["months"]]] for k in TOWNS], "fee": [[int(r["상수도구경(mm)"]), int(r["적용금액(원)"])] for r in read(tariff) if r["지자체"] == "완도군"]}
    page = Path(__file__).parent.parent / "static" / "index.html"
    html, n = re.subn(r"var DATA = .*?;/\*DATA\*/", lambda _: "var DATA = " + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";/*DATA*/", page.read_text(encoding="utf-8"))
    if n != 1:
        sys.exit("static/index.html에서 자료 자리를 못 찾았어요.")
    page.write_text(html, encoding="utf-8")
    print("기간", months[0][0], "~", months[0][-1], "· 기준 벗어난 검사", sum(bool(m["bad"]) for p in plants.values() for m in p["months"]), "건")
    print("다른 해 자료면 index.html의 '2025년' 글자도 바꿔 주세요.")


main(*sys.argv[1:])
