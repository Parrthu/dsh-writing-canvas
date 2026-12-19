"""Smoke-test list continuation by reading the actual generated Word package."""
import json
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
VALUE = "{" + NS["w"] + "}val"
NUM_ID = "{" + NS["w"] + "}numId"
FIXTURE = "导语。\n\n3. 一号条目\n\n   独立的缩进说明\n4. 二号条目\n\n小结。\n\n7) 新列表\n8) 继续编号"


def check(compiler):
    with tempfile.TemporaryDirectory(prefix="canvas-docx-") as tmp:
        root = Path(tmp)
        output = root / "编号.docx"
        job = root / "job.json"
        job.write_text(json.dumps({
            "outPath": str(output),
            "content": FIXTURE,
            "spec": {"body": {"fontEastAsia": "宋体", "sizePt": 12}},
        }, ensure_ascii=False), encoding="utf-8")
        result = subprocess.run([sys.executable, str(compiler), str(job)], capture_output=True,
                                text=True, encoding="utf-8", timeout=30, check=True)
        result_json = json.loads(result.stdout)
        assert result_json["ok"], result_json
        with zipfile.ZipFile(output) as archive:
            document = ET.fromstring(archive.read("word/document.xml"))
            numbering = ET.fromstring(archive.read("word/numbering.xml"))
        ordered = []
        for paragraph in document.findall("./w:body/w:p", NS):
            num_id = paragraph.find("./w:pPr/w:numPr/w:numId", NS)
            if num_id is None:
                continue
            text = "".join(n.text or "" for n in paragraph.findall(".//w:t", NS))
            ordered.append((num_id.attrib[VALUE], text))
        ids = [num for num, _ in ordered]
        expected = ["一号条目独立的缩进说明", "二号条目", "新列表", "继续编号"]
        assert [text for _, text in ordered] == expected, ordered
        assert ids[0] == ids[1] and ids[2] == ids[3] and ids[0] != ids[2], ids
        starts = {}
        for group in numbering.findall("./w:num", NS):
            override = group.find("./w:lvlOverride/w:startOverride", NS)
            if override is not None:
                starts[group.attrib[NUM_ID]] = override.attrib[VALUE]
        assert (starts.get(ids[0]), starts.get(ids[2])) == ("3", "7"), starts


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: check_docx_numbering.py PATH_TO_DOCX_TOOL")
    check(Path(sys.argv[1]).resolve())
    print("Generated DOCX preserves numbering through indented paragraphs and restarts a new group.")
