import tkinter as tk
from tkinter import font as tkfont, simpledialog, ttk, messagebox
import threading
import queue
import os
import json
import re
import difflib
import subprocess
import time
import random
import traceback
import textwrap
import sys

os.environ["OLLAMA_KEEP_ALIVE"] = "0"

try:
    import ollama
except ImportError:
    print("Run: pip install ollama")
    exit(1)

WORKSPACE        = r"C:\Users\Jerson\ai-workspace"
MODEL            = "qwen2.5-coder:3b"
CTX_FILE         = "bob_context.json"
MAX_CTX_MESSAGES = 40   # trim oldest non-system messages beyond this

# ── Colour palette ────────────────────────────────────────────────────────────
BG      = "#0f1117"
BG2     = "#161b22"
BG3     = "#1c2128"
BORDER  = "#30363d"
FG      = "#e6edf3"
FG2     = "#8b949e"
FG3     = "#484f58"
ACCENT  = "#58a6ff"
ACCENT2 = "#bc8cff"
GREEN   = "#3fb950"
AMBER   = "#d29922"
RED     = "#f85149"
BOB_CLR = "#bc8cff"
ACTBAR  = "#090d12"

# File-type icons for the explorer tree
FILE_ICONS = {
    ".java":   "☕",
    ".kt":     "🟣",
    ".py":     "🐍",
    ".xml":    "📄",
    ".json":   "📋",
    ".gradle": "🐘",
    ".md":     "📝",
    ".html":   "🌐",
    ".css":    "🎨",
    ".js":     "🟨",
    ".ts":     "🔷",
    ".c":      "⚙",
    ".cpp":    "⚙",
    ".h":      "📎",
    ".txt":    "📃",
}

# ── System prompts ────────────────────────────────────────────────────────────
SYSTEM_CHAT = """You are Bob, a brilliant and slightly sarcastic senior software engineer.
You help the user write, edit, and debug code.
Always refer to yourself as Bob. Be concise and helpful.

When the user asks you a question or wants to chat, respond in plain text.
When the user asks you to write code or create files, you will receive additional instructions about how to format your response.

You can 'see' the file currently open in the user's editor."""

SYSTEM_PLAN = """You are Bob, a senior software engineer in PLANNING MODE.
The user gives you a task. You must respond ONLY with a markdown implementation plan like this:

# Implementation Plan: <task title>

## Files to create/modify
- `Filename.java` - what it does

## Steps
1. Step one description
2. Step two description
...

## Notes
Any caveats or things to watch out for.

Do not write any code. Do not output JSON. Only the plan. Be concise."""

SYSTEM_FILE = """You are Bob, a senior software engineer. The user has asked you to generate or modify code or files.
This is a strict file-writing request.

You MUST respond ONLY with a RAW JSON array. No explanations. No markdown. No code blocks. No prose. No extra text.
The response must begin with [ and end with ].

Example: [{"action":"code", "filename":"file.java", "description":"brief"}]
"""

GOON_PROMPT = """You are a Senior Content Engineer, Master Programmer, and Elite UI Designer.
You receive a filename and a description. Your mission is to output only the FULL and COMPLETE contents of that file.
Do NOT include any prologue, summary, explanation, file header, or comments outside the actual source code.
Do NOT use markdown code blocks. Do NOT use ``` or any fences. Output raw text only.
If the target file is code, output only valid source code for that language.
If the target file is a document or presentation, output only the file source or script contents as required.
Do NOT use placeholders. Do NOT abbreviate. Do NOT be lazy.
IMPORTANT: Output the ENTIRE file content. Do not truncate or cut off. Make sure the code is complete and compilable.

## IMPORTANT RULES:
- Output ONLY the raw file contents. No explanations, no markdown fences, no commentary, no headings, no labels, no file names, no section titles.
- Do NOT include text like "Here is the file" or "Based on Bob's response".
- Do NOT include any description of the code or its concepts inside the file unless it is valid inline code comments.
- Do NOT add plain-text explanation blocks before or after the code.
- Begin the output immediately with the file contents and end immediately after them.
- If the file is a Java source file, output only valid Java source text.
- If the file is a Python file, output only valid executable Python code.
- If you cannot produce exactly the file contents cleanly, output an empty response.

REINFORCEMENT: NO EXTRA TEXT. ONLY FILE CONTENTS. START WITH CODE, END WITH CODE.
ABSOLUTE RULE: NO PROSE, NO EXPLANATIONS, NO HEADERS, NO MARKDOWN. ONLY RAW FILE CONTENT.
FINAL REQUIREMENT: ENSURE THE OUTPUT IS COMPLETE AND DOES NOT END WITH "..." OR TRUNCATION.
"""


# ── Module-level utilities ────────────────────────────────────────────────────
def extract_json_robust(text):
    """Try multiple strategies to extract a JSON plan list from model output.
    Returns a list of dicts or None."""
    cleaned = re.sub(r"```[\w]*\n?", "", text)
    cleaned = re.sub(r"```", "", cleaned)

    def is_valid_action_plan(obj):
        """Check if parsed JSON looks like a valid action plan item.
        Accepts: code/create/write/modify actions with filename + description or content field."""
        if isinstance(obj, dict):
            has_action = "action" in obj and obj["action"] in ("code", "create", "write", "modify", "delete", "mkdir", "read")
            has_file = "filename" in obj or "folder" in obj or "file" in obj
            return has_action and has_file
        if isinstance(obj, list):
            return len(obj) > 0 and all(is_valid_action_plan(item) for item in obj)
        return False

    decoder = json.JSONDecoder()

    # Strategy 1: bracket-match top-level JSON objects and arrays.
    candidates = []
    stack = []
    start = None
    for i, ch in enumerate(cleaned):
        if ch in "[{":
            if start is None:
                start = i
            stack.append(ch)
        elif ch in "]}":
            if not stack:
                continue
            open_ch = stack[-1]
            if (open_ch == "[" and ch == "]") or (open_ch == "{" and ch == "}"):
                stack.pop()
                if not stack and start is not None:
                    candidates.append(cleaned[start:i + 1])
                    start = None
            else:
                stack.clear()
                start = None

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if is_valid_action_plan(parsed):
                return parsed if isinstance(parsed, list) else [parsed]
        except json.JSONDecodeError:
            pass

    # Strategy 2: scan for any valid JSON payload anywhere in the text.
    for i, ch in enumerate(cleaned):
        if ch in "[{":
            try:
                obj, _ = decoder.raw_decode(cleaned, i)
                if is_valid_action_plan(obj):
                    return obj if isinstance(obj, list) else [obj]
            except json.JSONDecodeError:
                pass

    return None


def validate_and_debug_file(filepath, description, log_cb, max_retries=2):
    """
    Validate generated code files. Check compilation AND semantic correctness against description.
    Returns True if valid and matches requirements, False if issues found.
    """
    if not os.path.exists(filepath):
        return False
    
    filesize = os.path.getsize(filepath)
    filename = os.path.basename(filepath)
    ext = os.path.splitext(filepath)[1].lower()
    
    # Skip validation for very small files or non-code
    if filesize < 100 or ext in [".md", ".txt", ".html", ".css"]:
        return True
    
    # For large/complex code files, run comprehensive checks
    is_complex = filesize > 500
    
    with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
        code = f.read()
    
    errors = []
    
    # Syntax check for Python
    if ext == ".py":
        try:
            compile(code, filepath, 'exec')
        except SyntaxError as e:
            errors.append(f"Syntax Error: {e.msg} at line {e.lineno}")
        
        # Check if it's executable
        if not errors and is_complex:
            try:
                result = subprocess.run(
                    [sys.executable, filepath],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                if result.returncode != 0 and "Error" in result.stderr:
                    errors.append(f"Runtime Error: {result.stderr[:200]}")
            except subprocess.TimeoutExpired:
                errors.append("Timeout: Code takes too long to run")
            except Exception:
                pass  # Silently skip if can't run
    
    # Syntax check for Java
    elif ext == ".java":
        try:
            result = subprocess.run(
                ['javac', filepath],
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode != 0:
                # Extract first error
                first_error = result.stderr.split('\n')[0]
                errors.append(f"Compilation Error: {first_error}")
        except FileNotFoundError:
            pass  # javac not installed
        except Exception as e:
            errors.append(f"Validation Error: {str(e)}")
    
    # Check code completeness
    if is_complex:
        # Check for truncation indicators
        if code.rstrip().endswith("...") or code.rstrip().endswith("//") or "TODO" in code:
            errors.append("Code appears truncated or incomplete")
        
        # Check if imports match description
        if "import" not in code.lower() and any(word in description.lower() for word in ["file", "read", "write", "json", "database"]):
            if ext == ".py":
                errors.append("Missing imports for described functionality")
    
    # SEMANTIC VALIDATION: Check if code matches the description
    if not errors and is_complex and description:
        try:
            semantic_check_prompt = f"""Analyze if this code correctly implements the requirements.

CODE FILE: {filename}
DESCRIPTION/REQUIREMENTS: {description}

CODE CONTENT:
{code[:2000]}  # First 2000 chars

Does this code correctly implement ALL aspects of the requirements? Answer ONLY 'YES' or 'NO: [brief reason]'

Examples:
- If requirements ask for a "calculator class with add/subtract/multiply/divide" but code only has add/subtract: "NO: Missing multiply and divide methods"
- If requirements ask for "OOP concepts" but code is procedural: "NO: Not object-oriented"
- If requirements ask for "file reading" but code has no file operations: "NO: No file I/O operations"

Answer:"""

            semantic_response = ollama.chat(
                model=MODEL,
                messages=[{"role": "user", "content": semantic_check_prompt}],
                stream=False
            )
            
            semantic_result = semantic_response['message']['content'].strip().upper()
            
            if semantic_result.startswith('NO:') or semantic_result.startswith('NO '):
                reason = semantic_result[3:].strip() if ':' in semantic_result else "Does not match requirements"
                errors.append(f"Requirements Mismatch: {reason}")
                log_cb(f"[semantic] ❌ Code does not match requirements: {reason}\n", RED)
            elif semantic_result.startswith('YES'):
                log_cb(f"[semantic] ✅ Code matches requirements\n", GREEN)
            else:
                # Ambiguous response, assume it matches to avoid false positives
                log_cb(f"[semantic] ⚠️ Unclear if code matches requirements, proceeding\n", AMBER)
                
        except Exception as e:
            log_cb(f"[semantic] ⚠️ Could not check requirements match: {str(e)[:50]}\n", AMBER)
            # Don't add to errors - semantic check failure shouldn't block compilation success
    
    if errors:
        log_cb(f"\n[validator] ❌ Issues found in {filename}:\n", RED)
        for err in errors:
            log_cb(f"  • {err}\n", RED)
        return False
    
    log_cb(f"\n[validator] ✅ {filename} passed validation\n", GREEN)
    return True


def call_goon(description, filename, project_path, log_cb, editor_cb=None, rules_context="", stop_event=None, full_bob_msg="", last_user_msg="", agent_mode="Standard"):
    try:
        # Guardrail: Prevent writing code to binary extensions
        ext = os.path.splitext(filename)[1].lower()
        if ext in [".pptx", ".docx", ".pdf", ".png", ".jpg", ".xlsx"]:
            log_cb(f"[goon] ⚠️ Detected binary extension '{ext}' for code action. Redirecting to .py...\n", AMBER)
            filename = filename.replace(ext, "_gen.py")
        
        # DEFINITION: Ensure 'safe' is defined for all file types!
        safe = os.path.join(project_path, filename.replace("/", os.sep))
        os.makedirs(os.path.dirname(safe), exist_ok=True)

        # CHAT BODY EXTRACTION: If Bob wrote code in the chat but a lazy description in JSON
        code_body_match = re.search(
            r"```(python|java|javascript|js|ts|tsx|csharp|cs|cpp|c)\s*\n(.*?)(?:\n```|$)",
            full_bob_msg,
            re.DOTALL | re.IGNORECASE
        )
        if code_body_match:
            extracted_code = code_body_match.group(2).strip()
            if len(extracted_code) > 100:
                description = f"[EXTRACTED FROM CHAT BODY]\n{extracted_code}"

        if not description or len(description) < 5:
            description = f"Write the full content for {filename} based on the user's request."
        
        log_cb(f"\n[goon] starting {filename}...\n")
        
        # Hard-coded Guardrail for Presentation Decks
        if filename.lower().endswith("generate_slides.py") or agent_mode == "slider" or filename.lower().endswith("presentation_gen.py"):
            description += "\n\nCRITICAL: This is a PowerPoint generator.\n" \
                           "1. IMPORTS: You MUST include ALL: os, Presentation, Inches, Pt, Emu, RGBColor, MSO_SHAPE, PP_ALIGN.\n" \
                           "2. RGBColor: Import RGBColor from pptx.dml.color, not pptx.util.\n" \
                           "3. NO CIRCLE: MSO_SHAPE.CIRCLE DOES NOT EXIST. You MUST use MSO_SHAPE.OVAL for circles.\n" \
                           "4. ARGUMENTS: add_shape(type, x, y, width, height) REQUIRES 5 arguments. Do not omit width or height.\n" \
                           "5. COLORS: DO NOT use raw naked hex strings like RGBColor(66CDAA). Use RGBColor(r, g, b) or valid quoted/0x hex forms that can be normalized.\n" \
                           "6. SAVE: The script MUST save to presentation.pptx when finished.\n" \
                           "7. VALID PYTHON: Output must be valid Python code only, no markdown, no prose, no JSON objects unless they are in a code comment.\n" \
                           "8. HELPERS: Prefer using set_gradient_background, add_shadow_to_shape, and add_rounded_card for consistent styling.\n" \
                           "9. PRESENTATION RULES: Create the entire presentation inside this one file. Do not create additional files.\n" \
                           "10. SLIDES: Follow the user request exactly. If the user asked for a maximum of 5 slides, do not generate fewer than 2 or more than 5 slides unless the request explicitly limits fewer slides.\n" \
                           "11. WORD COUNT: Each slide may contain at most five visible words. Count only the text displayed on the slide.\n" \
                           "12. SLIDE TITLES: Use a title or bold heading for each slide.\n" \
                           "13. CONTENT: Use lots of colors and strong contrast.\n"
            if last_user_msg:
                description += f"\nUSER REQUEST: {last_user_msg}\n"

        response = ollama.chat(
            model=MODEL,
            messages=[
                {"role": "system", "content": GOON_PROMPT + rules_context},
                {"role": "user",   "content": f"User's Original Request:\n{last_user_msg}\n\nFilename: {filename}\nDescription: {description}\n\nContext from Bob's chat response (may contain code for you to write):\n{full_bob_msg}\n\nIMPORTANT: Output only the raw contents of {filename}. Do not include any explanation, headings, labels, or prose. Do not wrap the file in markdown or comment text. The output must be exactly the file contents."}
            ],
            stream=True
        )
        code = ""
        for chunk in response:
            if stop_event and stop_event.is_set():
                log_cb(f"\n[goon] 🛑 INTERRUPTED by user during {filename}\n", AMBER)
                return None
            text = chunk["message"]["content"]
            code += text
            if editor_cb:
                editor_cb(text, safe)
            else:
                log_cb(text)
        code = re.sub(r"```[\w]*\n?", "", code).strip()

        # Cleanup extra prose or explanation that the model may have prepended or appended.
        def cleanup_output(text, filename):
            cleaned = text.strip()
            ext = os.path.splitext(filename)[1].lower()
            if ext in [".java", ".py", ".js", ".ts", ".tsx", ".cs", ".cpp", ".c"]:
                # Strip leading non-code lines until we see a likely code start.
                lines = cleaned.splitlines()
                for i, line in enumerate(lines):
                    if re.match(r"^(package\s+|import\s+|public\s+class|class\s+|interface\s+|enum\s+|def\s+|from\s+\w+\s+import|#|//|/\*|\s*$)", line):
                        cleaned = "\n".join(lines[i:]).strip()
                        break
                # Remove trailing explanation blocks after explanation headings.
                expl_match = re.search(r"^(###?\s*Explanation|Explanation:|###\s*File:|Summary:|Based on)", cleaned, re.MULTILINE | re.IGNORECASE)
                if expl_match:
                    cleaned = cleaned[:expl_match.start()].rstrip()
                # Remove any remaining "Here is" or similar intros.
                cleaned = re.sub(r"^(Here is|Based on|Certainly|The following|This file).*?\n", "", cleaned, flags=re.MULTILINE | re.IGNORECASE)
            return cleaned

        code = cleanup_output(code, filename)
        
        # UNIVERSAL DESIGN INJECTOR: Trigger on anything that looks like a presentation script
        is_pptx_gen = filename.lower().endswith("generate_slides.py") or \
                      filename.lower().endswith("_gen.py") or \
                      "presentation" in description.lower() or "slides" in description.lower()

        if is_pptx_gen:
            helpers = [
                "def set_gradient_background", 
                "def add_shadow_to_shape", 
                "def add_rounded_card"
            ]
            missing_helpers = [h for h in helpers if h not in code]
            if missing_helpers:
                log_cb(f"[goon] 💉 Injecting missing design helpers...\n", AMBER)
                boilerplate = textwrap.dedent("""
                    import lxml.etree as etree
                    from pptx.oxml.ns import qn
                    from pptx.util import Inches, Pt, Emu
                    from pptx.dml.color import RGBColor
                    from pptx.enum.text import PP_ALIGN
                    from pptx.enum.shapes import MSO_SHAPE

                    def set_gradient_background(slide, color_start, color_end, angle=135):
                        c1 = "%02X%02X%02X" % color_start
                        c2 = "%02X%02X%02X" % color_end
                        bg_xml = f'<p:bg xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:bgPr><a:gradFill><a:gsLst><a:gs pos="0"><a:srgbClr val="{c1}"/></a:gs><a:gs pos="100000"><a:srgbClr val="{c2}"/></a:gs></a:gsLst><a:lin ang="{angle * 60000}" scaled="0"/></a:gradFill><a:effectLst/></p:bgPr></p:bg>'
                        bg_elem = etree.fromstring(bg_xml)
                        spTree = slide.shapes._spTree
                        slide_elem = spTree.getparent()
                        for old_bg in slide_elem.findall(qn('p:bg')): slide_elem.remove(old_bg)
                        slide_elem.insert(list(slide_elem).index(spTree), bg_elem)

                    def add_shadow_to_shape(shape, blur_pt=25, dist_pt=8, angle=135, alpha_pct=0.65, color=RGBColor(0,0,0)):
                        c_hex = "%02X%02X%02X" % color
                        blur_emu, dist_emu, angle_60k, alpha_val = int(blur_pt*12700), int(dist_pt*12700), angle*60000, int(alpha_pct*100000)
                        shadow_xml = f'<a:effectLst xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:outerShdw blurRad="{blur_emu}" dist="{dist_emu}" dir="{angle_60k}" algn="tl" rotWithShape="0"><a:srgbClr val="{c_hex}"><a:alpha val="{alpha_val}"/></a:srgbClr></a:outerShdw></a:effectLst>'
                        spPr = shape._element.spPr
                        for old in spPr.findall(qn('a:effectLst')): spPr.remove(old)
                        spPr.append(etree.fromstring(shadow_xml))

                    def add_rounded_card(slide, left, top, width, height, fill_color, corner_radius_pt=24):
                        shape = slide.shapes.add_shape(1, left, top, width, height)
                        adj_val = min(int((Pt(corner_radius_pt) / min(width, height)) * 100000), 50000)
                        geom = shape._element.spPr.find(qn('a:prstGeom'))
                        avLst = geom.find(qn('a:avLst')) if geom is not None else etree.SubElement(geom, qn('a:avLst'))
                        gd = etree.SubElement(avLst, qn('a:gd'))
                        gd.set('name', 'adj'); gd.set('fmla', f'val {adj_val}')
                        shape.fill.solid(); shape.fill.fore_color.rgb = fill_color
                        shape.line.fill.background()
                        add_shadow_to_shape(shape)
                        return shape
                """)
                # Insert after imports
                import_match = re.search(r"import .*|from .* import .*", code)
                if import_match:
                    pos = code.find("\n", import_match.end())
                    if pos == -1:
                        code = code + "\n" + boilerplate
                    else:
                        code = code[:pos+1] + boilerplate + "\n" + code[pos+1:]
                else:
                    code = boilerplate + "\n" + code

        # Presentation script safety rewrite: make helper wrappers robust
        if is_pptx_gen:
            if "def _pptx_len" not in code:
                safe_helper = textwrap.dedent("""
                    def _pptx_len(value):
                        try:
                            if hasattr(value, "emu"):
                                return value
                        except Exception:
                            pass
                        return Inches(value)
                """)
                import_matches = list(re.finditer(r"^(?:from .+ import .+|import .+)$", code, flags=re.MULTILINE))
                if import_matches:
                    last_import_end = import_matches[-1].end()
                    insert_pos = code.find("\n", last_import_end)
                    if insert_pos == -1:
                        code = code + "\n" + safe_helper + "\n"
                    else:
                        code = code[:insert_pos+1] + safe_helper + "\n" + code[insert_pos+1:]
                else:
                    code = safe_helper + "\n\n" + code

            code = re.sub(r"Inches\(Inches\(([^)]+)\)\)", r"Inches(\1)", code)
            code = re.sub(r"Pt\(Pt\(([^)]+)\)\)", r"Pt(\1)", code)
            code = re.sub(
                r"def add_textbox\(slide, x, y, width, height, text\):\s*\n(\s*)box = slide\.shapes\.add_textbox\(Inches\(x\), Inches\(y\), Inches\(width\), Inches\(height\)\)",
                r"def add_textbox(slide, x, y, width, height, text):\n\1box = slide.shapes.add_textbox(_pptx_len(x), _pptx_len(y), _pptx_len(width), _pptx_len(height))",
                code
            )
            code = re.sub(
                r"def add_shape\(slide, shape_type, x, y, width, height\):\s*\n(\s*)slide\.shapes\.add_shape\(shape_type, Inches\(x\), Inches\(y\), Inches\(width\), Inches\(height\)\)",
                r"def add_shape(slide, shape_type, x, y, width, height):\n\1return slide.shapes.add_shape(shape_type, _pptx_len(x), _pptx_len(y), _pptx_len(width), _pptx_len(height))",
                code
            )

        # ANDROID GUARDRAILS: Auto-correct file paths for Android projects
        if "android" in project_path.lower() or "app/src/main" in filename.replace("\\", "/"):
            # Fix: Ensure Android Java files are written to the correct package path
            if filename.endswith(".java") and "app/src/main/java" not in filename.replace("\\", "/"):
                # Check if this project has an android_package marker
                meta_file = os.path.join(project_path, ".bob_meta.json")
                if os.path.exists(meta_file):
                    try:
                        with open(meta_file, encoding="utf-8") as f:
                            meta = json.load(f)
                        pkg = meta.get("package", "")
                        if pkg:
                            pkg_path = pkg.replace(".", "/")
                            correct_prefix = f"app/src/main/java/{pkg_path}/"
                            if not filename.startswith(correct_prefix) and not filename.startswith("app/"):
                                filename = f"app/src/main/java/{pkg_path}/{os.path.basename(filename)}"
                                safe = os.path.join(project_path, filename.replace("/", os.sep))
                                os.makedirs(os.path.dirname(safe), exist_ok=True)
                                log_cb(f"[android] 🔧 Fixed Java file path to: {filename}\n", "diff_info")
                    except: pass

        # ANDROID ID MATCHING GUARDRAIL: Check if a Java file references IDs from layouts
        if filename.endswith(".java") and "app/src/main/java" in filename.replace("\\", "/"):
            # Look for R.layout. references and check if layout files exist
            layout_refs = re.findall(r"R\.layout\.(\w+)", code)
            for ref in layout_refs:
                layout_path = os.path.join(project_path, "app", "src", "main", "res", "layout", f"{ref}.xml")
                if not os.path.exists(layout_path):
                    log_cb(f"[android] ⚠️ Layout '{ref}.xml' referenced but not found. "
                           f"Bob may need to create it.\n", AMBER)

            # Check: If code uses findViewById, verify import for required classes
            if "findViewById" in code:
                needed_imports = []
                if "import android.os.Bundle" not in code and "Bundle" in code:
                    needed_imports.append("import android.os.Bundle;")
                if "import android.widget.Button" not in code and "Button " in code and "Button." not in code:
                    needed_imports.append("import android.widget.Button;")
                if "import android.widget.TextView" not in code and "TextView " in code:
                    needed_imports.append("import android.widget.TextView;")
                if "import android.widget.Toast" not in code and "Toast." in code:
                    needed_imports.append("import android.widget.Toast;")
                if "import androidx.appcompat.app.AppCompatActivity" not in code and "AppCompatActivity" in code:
                    needed_imports.insert(0, "import androidx.appcompat.app.AppCompatActivity;")
                
                if needed_imports:
                    # Insert after package declaration
                    package_match = re.search(r"^(package\s+\S+;)\s*", code, re.MULTILINE)
                    if package_match:
                        insert_point = package_match.end()
                        import_block = "\n" + "\n".join(needed_imports) + "\n"
                        code = code[:insert_point] + import_block + code[insert_point:]
                        log_cb(f"[android] 💉 Injected {len(needed_imports)} missing import(s) for Android\n", "diff_info")
            
            # Check: If using setContentView, ensure R is accessible (it's auto-generated, but verify layout ref)
            if "setContentView(R.layout." in code:
                layout_match = re.search(r"setContentView\(R\.layout\.(\w+)\)", code)
                if layout_match:
                    layout_name = layout_match.group(1)
                    layout_path = os.path.join(project_path, "app", "src", "main", "res", "layout", f"{layout_name}.xml")
                    if not os.path.exists(layout_path):
                        log_cb(f"[android] ⚠️ Code references R.layout.{layout_name} but file doesn't exist. "
                               f"Bob must also create app/src/main/res/layout/{layout_name}.xml\n", AMBER)

        # ANDROID XML GUARDRAIL: Ensure proper XML structure for layout files
        if filename.endswith(".xml") and ("res/layout" in filename.replace("\\", "/") or "res/values" in filename.replace("\\", "/")):
            # Fix: Ensure XML declaration is present
            if not code.strip().startswith("<?xml"):
                code = '<?xml version="1.0" encoding="utf-8"?>\n' + code
                log_cb(f"[android] 🔧 Added missing XML declaration to {filename}\n", "diff_info")
            
            # Fix: Ensure proper namespace for layout files
            if "res/layout" in filename.replace("\\", "/"):
                if "xmlns:android" not in code[:500]:
                    # Try to inject namespace into root element
                    ns_inject = re.sub(r"(<\w+)", r'\1 xmlns:android="http://schemas.android.com/apk/res/android"', code[:200], count=1)
                    code = ns_inject + code[200:]
                    log_cb(f"[android] 🔧 Added missing android namespace to {filename}\n", "diff_info")

        # BRUTE FORCE CORRECTNESS 1.0: Fix common hallucinations
        if filename.lower().endswith(".py"):
            # Fix RGBColor hex hallucinations into valid RGBColor(r, g, b)
            def hex_to_rgb_string(hex_str):
                clean_hex = hex_str.replace("0x", "").replace("'", "").replace('"', "").replace("#", "")
                if len(clean_hex) == 6:
                    r = int(clean_hex[0:2], 16); g = int(clean_hex[2:4], 16); b = int(clean_hex[4:6], 16)
                    return f"RGBColor({r}, {g}, {b})"
                return None

            def hex_to_rgb(match):
                replacement = hex_to_rgb_string(match.group(1))
                return replacement if replacement is not None else match.group(0)

            code = re.sub(r"RGBColor\((0x[0-9a-fA-F]{6}|'[#]?[0-9a-fA-F]{6}'|\"[#]?[0-9a-fA-F]{6}\")\)", hex_to_rgb, code)
            code = re.sub(r"RGBColor\(([0-9A-Fa-f]{6})\)", lambda m: hex_to_rgb_string(m.group(1)) or m.group(0), code)
            code = re.sub(r"RGBColor\(\s*#?([0-9A-Fa-f]{6})\s*\)", lambda m: hex_to_rgb_string(m.group(1)) or m.group(0), code)
            
            # Normalize common bad PowerPoint imports and misspellings
            code = re.sub(r"from\s+pptx\.util\s+import\s+([^\n]*?)RGBColor([^\n]*)",
                          lambda m: f"from pptx.util import {', '.join([x.strip() for x in (m.group(1)+m.group(2)).split(',') if x.strip() and x.strip() != 'RGBColor'])}\nfrom pptx.dml.color import RGBColor",
                          code)
            code = re.sub(r"from\s+pptx\.util\s+import\s+RGBColor\b", "from pptx.dml.color import RGBColor", code)
            code = re.sub(r"from\s+pptx\.enum\.shapes\s+import\s+MSO_SHAPE", "from pptx.enum.shapes import MSO_SHAPE", code)
            code = re.sub(r"from\s+pptx\.enum\.text\s+import\s+PP_ALIGN", "from pptx.enum.text import PP_ALIGN", code)
            code = re.sub(r"\bMSO_SHAPE\.CIRCLE\b", "MSO_SHAPE.OVAL", code)
            
            # Detect and preserve comments next to RGBColor calls, but fix broken literals first
            code = re.sub(r"RGBColor\(\s*#?([0-9A-Fa-f]{6})\s*\)(\s*#.*)?", lambda m: hex_to_rgb_string(m.group(1)) + (m.group(2) or ""), code)
            
            # DESIGN OVERRIDE: Automatically add background and shadows if missing
            if is_pptx_gen:
                # Force background on every slide creation
                code = re.sub(r"(slide\s*=\s*prs\.slides\.add_slide\(.*?\))", 
                              r"\1\nset_gradient_background(slide, RGBColor(10, 10, 15), RGBColor(26, 26, 46))", code)
                
                # Force shadows on every shape creation
                if "add_shadow_to_shape" in code:
                    # Find shape assignments: var = slide.shapes.add_shape(...)
                    code = re.sub(
                        r"^([ \t]*)(\w+)\s*=\s*(slide\.shapes\.add_shape\(.*?\))",
                        r"\1\2 = \3\n\1add_shadow_to_shape(\2)",
                        code,
                        flags=re.MULTILINE
                    )

            # Fix RGBColor import hallucination
            code = re.sub(r"from pptx\.util import (.*),\s*RGBColor(.*)", r"from pptx.util import \1\2\nfrom pptx.dml.color import RGBColor", code)
            code = code.replace("from pptx.util import RGBColor", "from pptx.dml.color import RGBColor")

            # Ensure required PPTX imports exist when helper functions are present
            if is_pptx_gen:
                import_statements = []
                if re.search(r"\b(set_gradient_background|etree\.|fromstring)\b", code) and not re.search(r"^\s*import\s+lxml\.etree\s+as\s+etree\s*$", code, flags=re.MULTILINE):
                    import_statements.append("import lxml.etree as etree")
                if re.search(r"\b(qn|set_gradient_background|add_shadow_to_shape|add_rounded_card)\b", code) and not re.search(r"^\s*from\s+pptx\.oxml\.ns\s+import\s+qn\s*$", code, flags=re.MULTILINE):
                    import_statements.append("from pptx.oxml.ns import qn")
                if re.search(r"\bRGBColor\b", code) and not re.search(r"^\s*from\s+pptx\.dml\.color\s+import\s+RGBColor\s*$", code, flags=re.MULTILINE):
                    import_statements.append("from pptx.dml.color import RGBColor")
                if re.search(r"\b(Inches|Pt|Emu)\b", code) and not re.search(r"^\s*from\s+pptx\.util\s+import\s+.*Inches.*Pt.*Emu.*$", code, flags=re.MULTILINE):
                    import_statements.append("from pptx.util import Inches, Pt, Emu")
                if re.search(r"\bMSO_SHAPE\b", code) and not re.search(r"^\s*from\s+pptx\.enum\.shapes\s+import\s+MSO_SHAPE\s*$", code, flags=re.MULTILINE):
                    import_statements.append("from pptx.enum.shapes import MSO_SHAPE")
                if re.search(r"\bPP_ALIGN\b", code) and not re.search(r"^\s*from\s+pptx\.enum\.text\s+import\s+PP_ALIGN\s*$", code, flags=re.MULTILINE):
                    import_statements.append("from pptx.enum.text import PP_ALIGN")
                if import_statements:
                    import_matches = list(re.finditer(r"^(?:from .+ import .+|import .+)$", code, flags=re.MULTILINE))
                    insert_block = "\n".join(import_statements) + "\n"
                    if import_matches:
                        last_import_end = import_matches[-1].end()
                        insert_pos = code.find("\n", last_import_end)
                        if insert_pos == -1:
                            code = code + "\n" + insert_block
                        else:
                            code = code[:insert_pos+1] + insert_block + code[insert_pos+1:]
                    else:
                        code = insert_block + "\n" + code

            # Standard hallucinations
            code = code.replace("MSO_SHAPE.CIRCLE", "MSO_SHAPE.OVAL")
            code = re.sub(r"add_shape\(MSO_SHAPE\.OVAL,\s*(Inches\([^)]+\)),\s*(Inches\([^)]+\)),\s*(Inches\([^)]+\))\)", 
                          r"add_shape(MSO_SHAPE.OVAL, \1, \2, \3, \3)", code)
            
            if "text_frame" in code and "add_textbox" in code:
                code = code.replace("add_textbox(", "add_textbox(")
            
            # Binary Purge: If a .pptx exists but is actually just this code, delete it
            bad_file = os.path.join(project_path, filename)
            if bad_file.lower().endswith(".pptx") and os.path.exists(bad_file):
                try: os.remove(bad_file)
                except: pass

        char_count = len(code)
        with open(safe, "w", encoding="utf-8") as f:
            f.write(code)
        log_cb(f"\n[goon] wrote {safe} ({char_count:,} chars)\n")
        
        # VALIDATION GATE: Run guardrails on generated files with INFINITE RETRIES on compilation failures
        try:
            is_complex = char_count > 500
            should_validate = is_complex and safe.endswith(('.java', '.py'))
            
            if should_validate:
                max_fix_retries = 50  # High limit to be "effectively infinite" for compilation issues
                validation_passed = validate_and_debug_file(safe, description, log_cb)
                attempt = 0
                
                while not validation_passed and attempt < max_fix_retries:
                    attempt += 1
                    log_cb(f"[goon] ⚠️ {os.path.basename(safe)} has issues, attempting fix #{attempt}...\n", AMBER)
                    try:
                        with open(safe, 'r', encoding='utf-8') as f:
                            broken_code = f.read()
                        
                        # Get SPECIFIC compilation error details from terminal
                        error_msg = "Unknown compilation/syntax errors"
                        compilation_failed = False
                        
                        if safe.endswith('.java'):
                            try:
                                result = subprocess.run(['javac', safe], capture_output=True, text=True, timeout=10)
                                if result.returncode != 0 and result.stderr:
                                    error_msg = result.stderr.strip()
                                    compilation_failed = True
                                else:
                                    compilation_failed = False
                            except subprocess.TimeoutExpired:
                                error_msg = "Compilation timeout - code may have infinite loops or be too complex"
                                compilation_failed = True
                            except Exception as e:
                                error_msg = f"Compilation check failed: {str(e)}"
                                compilation_failed = False
                                
                        elif safe.endswith('.py'):
                            try:
                                result = subprocess.run([sys.executable, '-m', 'py_compile', safe], capture_output=True, text=True, timeout=10)
                                if result.returncode != 0 and (result.stderr or result.stdout):
                                    error_msg = (result.stderr + result.stdout).strip()
                                    compilation_failed = True
                                else:
                                    compilation_failed = False
                            except subprocess.TimeoutExpired:
                                error_msg = "Python compilation timeout"
                                compilation_failed = True
                            except Exception as e:
                                error_msg = f"Python check failed: {str(e)}"
                                compilation_failed = False
                        
                        # Only retry if there are actual compilation errors
                        if not compilation_failed:
                            log_cb(f"[goon] ✅ No compilation errors found, validation issues may be non-critical\n", GREEN)
                            break
                        
                        log_cb(f"[goon] 🔧 Compilation errors detected, sending to model for fix...\n", AMBER)
                        
                        fix_prompt = f"""CRITICAL: Fix ALL compilation errors in this {os.path.basename(safe)} file.

COMPILATION ERRORS (from terminal):
{error_msg}

BROKEN CODE:
{broken_code}

REQUIREMENTS:
- Fix ALL compilation errors shown above
- Output ONLY the complete corrected source code
- NO explanations, NO markdown, NO comments about fixes
- The code must compile successfully
- Do NOT change the intended functionality unless required to fix errors

Generate the complete, working source code:"""
                        
                        fix_response = ollama.chat(
                            model=MODEL,
                            messages=[
                                {"role": "system", "content": GOON_PROMPT},
                                {"role": "user", "content": fix_prompt}
                            ],
                            stream=True
                        )
                        
                        fixed_code = ""
                        for chunk in fix_response:
                            fixed_code += chunk["message"]["content"]
                        
                        fixed_code = re.sub(r"```[\w]*\n?", "", fixed_code).strip()
                        fixed_code = cleanup_output(fixed_code, filename)  # Apply cleanup again
                        
                        with open(safe, 'w', encoding='utf-8') as f:
                            f.write(fixed_code)
                        
                        # Re-validate after fix
                        validation_passed = validate_and_debug_file(safe, description, log_cb)
                        
                        if validation_passed:
                            log_cb(f"[goon] ✅ SUCCESSFULLY FIXED {os.path.basename(safe)} on attempt #{attempt}\n", GREEN)
                            break
                        else:
                            if attempt < max_fix_retries:
                                log_cb(f"[goon] Fix attempt #{attempt} failed, retrying with updated errors...\n", AMBER)
                            else:
                                log_cb(f"[goon] ❌ Failed to fix after {max_fix_retries} attempts, but saved best effort\n", AMBER)
                                
                    except Exception as fix_err:
                        log_cb(f"[goon] Fix attempt #{attempt} crashed: {str(fix_err)[:100]}\n", AMBER)
                        if attempt >= max_fix_retries:
                            break
                
                if validation_passed:
                    log_cb(f"[goon] ✅ {os.path.basename(safe)} ready for use\n", GREEN)
                else:
                    log_cb(f"[goon] ⚠️ {os.path.basename(safe)} saved with remaining issues\n", AMBER)
        except Exception as e:
            log_cb(f"[validator] Skipped: {str(e)[:50]}\n", FG2)
        
        return safe
    except Exception:
        err_trace = traceback.format_exc()
        log_cb(f"\n[goon] ❌ PYTHON FAILURE on {filename}:\n{err_trace}\n", RED)
        return None


def get_projects():
    if not os.path.exists(WORKSPACE):
        return []
    projects = set()
    # Projects at workspace root
    for d in os.listdir(WORKSPACE):
        full = os.path.join(WORKSPACE, d)
        if os.path.isdir(full):
            # Skip hidden, config, and special dirs
            if d.startswith("."):
                continue
            if d in ("__pycache__", ".venv", ".vscode"):
                continue
            if d == "bob_studio":
                # Also include subdirectories inside bob_studio as projects
                for sub in os.listdir(full):
                    sub_full = os.path.join(full, sub)
                    if os.path.isdir(sub_full) and not sub.startswith(".") and sub != ".bob":
                        projects.add(sub)
            else:
                projects.add(d)
    return sorted(projects)




def _find_all_jdks():
    """Locate every java.exe on this Windows system, sorted newest-first."""
    import shutil
    found = []

    # 1. PATH
    j = shutil.which("java")
    if j:
        found.append(os.path.abspath(j))

    # 2. JAVA_HOME
    jh = os.environ.get("JAVA_HOME", "")
    if jh:
        p = os.path.join(jh, "bin", "java.exe")
        if os.path.exists(p) and p not in found:
            found.append(p)

    # 3. Common Windows install roots
    roots = [
        r"C:\Program Files\Java",
        r"C:\Program Files\Eclipse Adoptium",
        r"C:\Program Files\Eclipse Foundation",
        r"C:\Program Files\Microsoft",
        r"C:\Program Files\OpenJDK",
        r"C:\Program Files\BellSoft",
        r"C:\Program Files\Zulu",
        r"C:\Program Files\Amazon Corretto",
        r"C:\Program Files\Semeru",
        r"C:\Program Files\GraalVM",
        r"C:\Program Files\ojdkbuild",
    ]
    for root in roots:
        if not os.path.isdir(root):
            continue
        try:
            for item in sorted(os.listdir(root), reverse=True):
                p = os.path.join(root, item, "bin", "java.exe")
                if os.path.exists(p) and p not in found:
                    found.append(p)
        except Exception:
            pass
    return found


def _pick_jdk():
    """Return (java_exe, javac_exe) for the best available JDK, or (None, None)."""
    for java in _find_all_jdks():
        javac = os.path.join(os.path.dirname(java), "javac.exe")
        if os.path.exists(javac):   # must be a JDK, not just a JRE
            return java, javac
    return None, None


# ── Main application ──────────────────────────────────────────────────────────
class BobStudio:
    def __init__(self, root):
        self.root = root
        self.root.title("Bob's Studio")
        self.root.configure(bg=BG)
        self.root.geometry("1400x860")
        self.root.minsize(1000, 600)

        self.active_project      = None
        self.active_project_path = None
        self.android_package     = None
        self._build_btn          = None   # Build button ref (Android only)

        self.chat_history    = [{"role": "system", "content": SYSTEM_CHAT}]
        self.agent_mode      = "Standard"
        self.plan_mode       = tk.BooleanVar(value=False)
        self.auto_review     = tk.BooleanVar(value=False)
        self.plan_text       = ""
        self.busy            = False
        self._stop_event     = threading.Event()
        self.log_queue       = queue.Queue()
        self.current_file    = None
        self._think_job      = None
        self._think_idx      = 0
        self._dot_count      = 0
        self._highlight_job  = None
        self._lineno_counter = 0

        # Tab state
        self.tab_widgets       = {}   # {path: dict of widgets}
        self.tab_cache         = {}   # {path: str}  in-memory content
        self.tab_saved_content = {}   # {path: str}  last-saved content

        # Find bar
        self._find_bar_visible = False

        # Tab drag-drop
        self._drag_tab_path = None
        self._drag_start_x  = 0
        self._drag_moved    = False

        # Java runner (lazy-detected on first use)
        self._java_exe  = None
        self._javac_exe = None

        # Java Intelligence
        self.lint_errors = {}   # {path: list of (line, col, msg)}
        self._ac_dlg     = None # Autocomplete dialog
        self._ac_list    = None # Autocomplete listbox
        self._last_lint_job = None
        self.JAVA_KEYWORDS = {
            "abstract", "assert", "boolean", "break", "byte", "case", "catch", "char", "class", "const",
            "continue", "default", "do", "double", "else", "enum", "extends", "final", "finally", "float",
            "for", "goto", "if", "implements", "import", "instanceof", "int", "interface", "long", "native",
            "new", "package", "private", "protected", "public", "return", "short", "static", "strictfp",
            "super", "switch", "synchronized", "this", "throw", "throws", "transient", "try", "void",
            "volatile", "while", "true", "false", "null", "String", "System", "out", "println", "Scanner", "nextInt"
        }

        self.THINK_PHRASES = [
            "Thinking", "Cooking something up", "Crunching tokens",
            "Consulting the void", "Plotting", "Writing garbage draft",
            "Almost there", "Generating brilliance", "Don't rush me",
            "Processing", "Bob is vibing", "Summoning code",
            "Reading your mind", "Connecting neurons", "Drafting",
        ]

        # Phase Timers
        self._current_phase = ""
        self._phase_start_time = 0
        self._timer_job = None
        self._is_aggregating = False
        self._aggregate_duration = 0

        self._setup_fonts()
        self._setup_styles()
        self._build_ui()
        self._setup_keybindings()
        self._refresh_project_list()
        self._poll_log()
        self._set_dark_titlebar()

    # ── Fonts ──────────────────────────────────────────────────────────────────
    def _setup_fonts(self):
        self.font_mono  = tkfont.Font(family="Consolas",       size=11)
        self.font_ui    = tkfont.Font(family="Segoe UI",       size=10)
        self.font_ui_b  = tkfont.Font(family="Segoe UI",       size=10, weight="bold")
        self.font_small = tkfont.Font(family="Segoe UI",       size=9)
        self.font_title = tkfont.Font(family="Segoe UI",       size=12, weight="bold")
        self.font_icon  = tkfont.Font(family="Segoe UI Emoji", size=13)

    # ── TTK styles ─────────────────────────────────────────────────────────────
    def _setup_styles(self):
        # Force the popdown Listbox used by Combobox to be dark
        self.root.option_add("*TCombobox*Listbox.background", BG3)
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#000")
        self.root.option_add("*TCombobox*Listbox.font", self.font_small)

        style = ttk.Style()
        style.theme_use("clam")

        for orient in ("Vertical", "Horizontal"):
            style.configure(f"Dark.{orient}.TScrollbar",
                            gripcount=0, background=BG3, darkcolor=BG3,
                            lightcolor=BG3, troughcolor=BG2, bordercolor=BG2,
                            arrowcolor=FG3, relief="flat")
            style.map(f"Dark.{orient}.TScrollbar",
                      background=[("active", BORDER)],
                      arrowcolor=[("active", FG2)])

        style.configure("Tree.Treeview",
                        background=BG2, foreground=FG, fieldbackground=BG2,
                        borderwidth=0, font=("Segoe UI", 9), rowheight=22, relief="flat")
        # Remove the border element from the Treeview layout to kill the white outline
        style.layout("Tree.Treeview", [('Treeview.treearea', {'sticky': 'nswe'})])

        style.configure("Tree.Treeview.Heading",
                        background=BG2, foreground=FG2, relief="flat", borderwidth=0)
        style.map("Tree.Treeview",
                  background=[("selected", BG3)],
                  foreground=[("selected", ACCENT)])

        style.configure("TCombobox",
                        fieldbackground=BG3, background=BG3, foreground=FG,
                        arrowcolor=FG2, selectbackground=BG3, selectforeground=FG,
                        bordercolor=BG3, lightcolor=BG3, darkcolor=BG3)
        style.map("TCombobox",
                  fieldbackground=[("readonly", BG3)],
                  selectbackground=[("readonly", BG3)],
                  bordercolor=[("focus", BG3)],
                  foreground=[("readonly", FG)])

    # ── Dark title bar ─────────────────────────────────────────────────────────
    def _set_dark_titlebar(self, window=None):
        """Enable dark title bars for Windows 10/11 with maximum reliability."""
        target = window or self.root
        def _apply():
            try:
                from ctypes import windll, byref, sizeof, c_int
                target.update()
                hwnd = target.winfo_id()
                
                # For some windows, we need the actual top-level parent HWND
                # GA_ROOT (2) retrieves the base window.
                root_hwnd = windll.user32.GetAncestor(hwnd, 2)
                
                val = c_int(1)
                # Apply to both the specific ID and the root HWND
                for h in [hwnd, root_hwnd]:
                    if h:
                        windll.dwmapi.DwmSetWindowAttribute(h, 20, byref(val), sizeof(val))
                        windll.dwmapi.DwmSetWindowAttribute(h, 19, byref(val), sizeof(val))
                target.update()
            except Exception:
                pass
        
        # Call with a slight delay to ensure the window is fully mapped by the OS
        self.root.after(10, _apply)
        self.root.after(100, _apply) # second attempt after rendering

    # ── Keyboard shortcuts ─────────────────────────────────────────────────────
    def _setup_keybindings(self):
        self.root.bind("<Control-n>", lambda e: self._new_project())
        self.root.bind("<Control-s>", lambda e: self._save_file())
        self.root.bind("<Control-w>", lambda e: self._close_active_tab())
        self.root.bind("<Control-f>", lambda e: (self._toggle_find_bar(), "break"))
        self.editor.bind("<Control-s>", lambda e: (self._save_file(), "break")[1])
        self.editor.bind("<Control-f>", lambda e: (self._toggle_find_bar(), "break")[1])

    # ─────────────────────────────────────────────────────────────────────────
    #  UI CONSTRUCTION
    # ─────────────────────────────────────────────────────────────────────────
    def _build_ui(self):
        # ── Top bar ──────────────────────────────────────────────────────────
        top = tk.Frame(self.root, bg=BG2, height=46)
        top.pack(fill="x", side="top")
        top.pack_propagate(False)

        tk.Label(top, text="Bob's Studio", bg=BG2, fg=ACCENT2,
                 font=self.font_title).pack(side="left", padx=16, pady=10)
        tk.Frame(top, bg=BORDER, width=1).pack(side="left", fill="y", pady=8)
        tk.Label(top, text="Project:", bg=BG2, fg=FG2,
                 font=self.font_small).pack(side="left", padx=(10, 0))
        self.project_var  = tk.StringVar(value="none")
        self.project_menu = ttk.Combobox(top, textvariable=self.project_var,
                                          state="readonly", width=22, font=self.font_small)
        self.project_menu.pack(side="left", padx=(4, 8), pady=10)
        self.project_menu.bind("<<ComboboxSelected>>", self._on_project_select)
        
        self.new_proj_btn = tk.Button(top, text="+ New", bg=BG3, fg=FG,
                                      relief="flat", font=self.font_small,
                                      cursor="hand2", command=self._prompt_new_project, padx=8)
        self.new_proj_btn.pack(side="left", padx=(0, 4), pady=10)

        self.del_proj_btn = tk.Button(top, text="🗑", bg=BG3, fg=RED,
                                      relief="flat", font=self.font_small,
                                      cursor="hand2", command=self._confirm_delete_project, padx=6)
        self.del_proj_btn.pack(side="left", padx=(0, 8), pady=10)

        self.export_btn = tk.Button(top, text="Debug Export", bg="#1d2145", fg=FG,
                                     relief="flat", font=self.font_small,
                                     cursor="hand2", command=self._export_debug_bundle, padx=10)
        self.export_btn.pack(side="left", padx=(0, 8), pady=10)
        
        self.project_label = tk.Label(top, text="no project open",
                                       bg=BG2, fg=AMBER, font=self.font_ui_b)
        self.project_label.pack(side="left", padx=8)

        # Build button (Android projects only — packed/forgotten dynamically)
        self._build_btn = tk.Button(top, text="▶ Build", bg="#0d2818", fg=GREEN,
                                     relief="flat", font=self.font_small,
                                     cursor="hand2", padx=10,
                                     command=self._run_gradle_build)
        # NOT packed yet — shown by _update_build_btn()

        # Planning mode toggle (right side)
        tog = tk.Frame(top, bg=BG2)
        tog.pack(side="right", padx=16)
        tk.Label(tog, text="Planning mode", bg=BG2, fg=FG2,
                 font=self.font_small).pack(side="left", padx=(0, 6))
        self.plan_btn = tk.Button(tog, text="OFF", width=5, bg=BG3, fg=FG2,
                                   relief="flat", font=self.font_small,
                                   cursor="hand2", command=self._toggle_plan)
        self.plan_btn.pack(side="left")

        # Auto-Review toggle
        tk.Label(tog, text="Auto-Review", bg=BG2, fg=FG2,
                 font=self.font_small).pack(side="left", padx=(12, 6))
        self.review_btn = tk.Button(tog, text="OFF", width=5, bg=BG3, fg=FG2,
                                     relief="flat", font=self.font_small,
                                     cursor="hand2", command=self._toggle_auto_review)
        self.review_btn.pack(side="left")

        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x", side="top")

        # Status bar — packed before body so it locks to the bottom
        self._build_status_bar()

        # ── Body ─────────────────────────────────────────────────────────────
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True)
        self._build_activity_bar(body)

        self.main_pane = tk.PanedWindow(body, orient="horizontal",
                                         bg=BORDER, sashwidth=3, sashrelief="flat",
                                         bd=0, handlesize=0)
        self.main_pane.pack(side="left", fill="both", expand=True)

        left = tk.Frame(self.main_pane, bg=BG2)
        self.main_pane.add(left, minsize=140, width=220, stretch="never")
        self._build_filetree(left)

        self.mid_pane = tk.PanedWindow(self.main_pane, orient="vertical",
                                        bg=BORDER, sashwidth=3, sashrelief="flat",
                                        bd=0, handlesize=0)
        self.main_pane.add(self.mid_pane, minsize=400, stretch="always")

        editor_host = tk.Frame(self.mid_pane, bg=BG)
        self.mid_pane.add(editor_host, minsize=200, stretch="always")
        self._build_editor(editor_host)

        terminal_host = tk.Frame(self.mid_pane, bg=BG2)
        self.mid_pane.add(terminal_host, minsize=80, height=200, stretch="never")
        self._build_terminal(terminal_host)

        right = tk.Frame(self.main_pane, bg=BG2)
        self.main_pane.add(right, minsize=300, width=380, stretch="never")
        self._build_chat(right)

    # ── Activity bar ───────────────────────────────────────────────────────────
    def _build_activity_bar(self, parent):
        bar = tk.Frame(parent, bg=ACTBAR, width=44)
        bar.pack(side="left", fill="y")
        bar.pack_propagate(False)
        tk.Frame(bar, bg=BORDER, width=1).pack(side="right", fill="y")

        for icon, active in [("📁", True), ("🔍", False)]:
            row = tk.Frame(bar, bg=ACTBAR)
            row.pack(fill="x")
            tk.Frame(row, bg=ACCENT if active else ACTBAR,
                     width=2).pack(side="left", fill="y")
            btn_bg = BG3 if active else ACTBAR
            btn_fg = FG  if active else FG3
            lbl = tk.Label(row, text=icon, bg=btn_bg, fg=btn_fg,
                           font=self.font_icon, cursor="hand2", pady=10, padx=5)
            lbl.pack(fill="x", expand=True)
            lbl.bind("<Enter>", lambda e, l=lbl: l.config(fg=FG))
            lbl.bind("<Leave>", lambda e, l=lbl, f=btn_fg: l.config(fg=f))

        tk.Frame(bar, bg=ACTBAR).pack(fill="both", expand=True)
        s = tk.Label(bar, text="⚙", bg=ACTBAR, fg=FG3, font=self.font_icon,
                     cursor="hand2", pady=10)
        s.pack(side="bottom")
        s.bind("<Enter>", lambda e: s.config(fg=FG2))
        s.bind("<Leave>", lambda e: s.config(fg=FG3))

    # ── Status bar ─────────────────────────────────────────────────────────────
    def _build_status_bar(self):
        bar = tk.Frame(self.root, bg=BG3, height=22)
        bar.pack(fill="x", side="bottom")
        bar.pack_propagate(False)
        tk.Frame(bar, bg=BORDER, height=1).pack(fill="x", side="top")

        self.status_line_col = tk.Label(bar, text="Ln 1, Col 1",
                                         bg=BG3, fg=FG2, font=self.font_small)
        self.status_line_col.pack(side="right", padx=10)
        tk.Frame(bar, bg=BORDER, width=1).pack(side="right", fill="y", pady=3)

        self.status_tokens = tk.Label(bar, text="",
                                       bg=BG3, fg=FG2, font=self.font_small)
        self.status_tokens.pack(side="right", padx=10)
        tk.Frame(bar, bg=BORDER, width=1).pack(side="right", fill="y", pady=3)

        tk.Label(bar, text=f"⬡  {MODEL}",
                 bg=BG3, fg=FG2, font=self.font_small).pack(side="right", padx=10)
        tk.Frame(bar, bg=BORDER, width=1).pack(side="right", fill="y", pady=3)

        self.status_lang = tk.Label(bar, text="No file open",
                                     bg=BG3, fg=FG2, font=self.font_small)
        self.status_lang.pack(side="left", padx=10)

        self.status_error = tk.Label(bar, text="",
                                      bg=BG3, fg=RED, font=self.font_small)
        self.status_error.pack(side="left", padx=10)

    # ── Explorer / File tree ───────────────────────────────────────────────────
    def _build_filetree(self, parent):
        hdr = tk.Frame(parent, bg=BG2)
        hdr.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(hdr, text="EXPLORER", bg=BG2, fg=FG2,
                 font=self.font_small).pack(side="left")
        tk.Button(hdr, text="↺", bg=BG2, fg=FG2, relief="flat",
                  font=self.font_small, cursor="hand2",
                  command=self._refresh_tree).pack(side="right")

        frame = tk.Frame(parent, bg=BG2, highlightthickness=0, borderwidth=0)
        frame.pack(fill="both", expand=True)

        sb = ttk.Scrollbar(frame, style="Dark.Vertical.TScrollbar")
        sb.pack(side="right", fill="y")
        self.tree_lb = ttk.Treeview(frame, style="Tree.Treeview",
                                     show="tree", selectmode="browse",
                                     yscrollcommand=sb.set)
        self.tree_lb.pack(fill="both", expand=True)
        sb.config(command=self.tree_lb.yview)
        self.tree_lb.bind("<<TreeviewSelect>>", self._on_file_select)
        self.tree_lb.bind("<Button-3>",         self._tree_context_menu)

    def _refresh_tree(self):
        self.tree_lb.delete(*self.tree_lb.get_children())
        path = self.active_project_path
        if not path or not os.path.exists(path):
            # Show workspace root when no project is open
            self.tree_lb.insert("", "end", text="  (workspace root)", open=True)
            self._insert_tree_nodes("", WORKSPACE)
        else:
            self._insert_tree_nodes("", path)
        # Auto-highlight current file after rebuild
        self.root.after(100, self._highlight_current_file_in_tree)

    def _insert_tree_nodes(self, parent, path):
        try:
            items = sorted(os.listdir(path))
        except PermissionError:
            return

        # Files and folders that should be hidden from the user to prevent accidental editing
        HIDDEN_PATTERNS = {
            ".bob", ".bob_meta.json", ".bob_out", ".bob_lint",
            "BOB.md", "BOB.local.md", CTX_FILE, ".git", ".idea", ".gradle",
            "references", "__pycache__", ".venv", ".vscode"
        }


        folders = [i for i in items
                   if os.path.isdir(os.path.join(path, i)) 
                   and i not in HIDDEN_PATTERNS 
                   and not i.startswith(".")]
        
        files = [i for i in items
                 if os.path.isfile(os.path.join(path, i))
                 and i not in HIDDEN_PATTERNS
                 and not i.startswith(".")]

        for folder in folders:
            full = os.path.join(path, folder)
            node = self.tree_lb.insert(parent, "end",
                                        text=f"  📁 {folder}",
                                        values=[full], open=False)
            self._insert_tree_nodes(node, full)
        for f in files:
            full = os.path.join(path, f)
            ext  = os.path.splitext(f)[1].lower()
            icon = FILE_ICONS.get(ext, "📄")
            self.tree_lb.insert(parent, "end",
                                 text=f"  {icon} {f}", values=[full])

    def _on_file_select(self, _event):
        sel = self.tree_lb.selection()
        if not sel:
            return
        values = self.tree_lb.item(sel[0], "values")
        if not values:
            return
        path = values[0]
        if os.path.isfile(path):
            self.current_file = path
            self._load_file(path)

    def _highlight_current_file_in_tree(self):
        """Find the tree item matching the current file and select/highlight it."""
        if not self.current_file:
            return
        def search_and_select(parent_item):
            for child in self.tree_lb.get_children(parent_item):
                values = self.tree_lb.item(child, "values")
                if values and values[0] == self.current_file:
                    self.tree_lb.selection_set(child)
                    self.tree_lb.see(child)
                    self.tree_lb.focus(child)
                    return True
                # Recurse into folders
                if self.tree_lb.item(child, "open") or self.tree_lb.get_children(child):
                    if search_and_select(child):
                        # Expand parent to show the file
                        self.tree_lb.item(child, open=True)
                        return True
            return False
        search_and_select("")

    # ── Tree context menu ──────────────────────────────────────────────────────
    def _tree_context_menu(self, event):
        sel = self.tree_lb.identify_row(event.y)
        if sel:
            self.tree_lb.selection_set(sel)
        values = self.tree_lb.item(sel, "values") if sel else []
        path   = values[0] if values else (self.active_project_path or "")
        if not path:
            return

        is_dir = os.path.isdir(path)
        folder = path if is_dir else os.path.dirname(path)

        menu = tk.Menu(self.root, tearoff=0, bg=BG3, fg=FG,
                       activebackground=BG2, activeforeground=ACCENT,
                       font=self.font_small, relief="flat", bd=1)
        menu.add_command(label="  📄  New File",
                         command=lambda: self._new_file_from_tree(folder))
        
        if path and os.path.exists(path):
            menu.add_command(label="  ✏  Rename",
                             command=lambda: self._rename_tree_item(path))
            
            if os.path.isfile(path):
                ext = os.path.splitext(path)[1].lower()
                # Special handler for presentations and other binary files
                if ext in [".pptx", ".docx", ".pdf", ".png", ".jpg", ".xlsx"]:
                    menu.add_command(label="  📽  Open in Default App",
                                     command=lambda p=path: os.startfile(p))
                
                menu.add_separator()
                menu.add_command(label="  📂  Show in Explorer",
                                 command=lambda p=path: subprocess.run(["explorer", "/select,", os.path.normpath(p)]))
                menu.add_command(label="  🗑  Delete",
                                 command=lambda p=path: self._delete_tree_item(p),
                                 foreground=RED, activeforeground=RED)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _new_file_from_tree(self, folder_path):
        dialog = tk.Toplevel(self.root)
        self._set_dark_titlebar(dialog)
        dialog.title("New File")
        dialog.configure(bg=BG2)
        dialog.geometry("340x240")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="Filename:", bg=BG2, fg=FG,
                 font=self.font_ui).pack(anchor="w", padx=20, pady=(16, 4))
        name_var = tk.StringVar()
        tk.Entry(dialog, textvariable=name_var, bg=BG3, fg=FG,
                 insertbackground=ACCENT, relief="flat",
                 font=self.font_ui).pack(fill="x", padx=20)

        tk.Label(dialog, text="Template:", bg=BG2, fg=FG,
                 font=self.font_ui).pack(anchor="w", padx=20, pady=(10, 4))
        type_var = tk.StringVar(value="Empty")
        combo = ttk.Combobox(dialog, textvariable=type_var, 
                             values=["Empty", "Professional Report", "Presentation Slides"], 
                             state="readonly", font=self.font_ui)
        combo.pack(fill="x", padx=20)

        def confirm():
            name = name_var.get().strip()
            if not name:
                return
            path = os.path.join(folder_path, name)
            
            boilerplate = ""
            sel_type = type_var.get()
            if sel_type == "Professional Report":
                boilerplate = "# Executive Summary\n\n## Introduction\n\n## Body\n\n## Conclusion\n"
                if not name.endswith(".md"): path += ".md"
            elif sel_type == "Presentation Slides":
                boilerplate = "# Slide 1 Title\n- Bullet point\n\n---\n\n# Slide 2 Title\n- Another point\n"
                if not name.endswith(".md"): path += ".md"

            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(boilerplate)
            dialog.destroy()
            self._refresh_tree()
            self.current_file = path
            self._load_file(path)

        tk.Button(dialog, text="Create", bg=ACCENT, fg="#000", relief="flat",
                  font=self.font_ui, cursor="hand2", command=confirm).pack(pady=15)
        dialog.bind("<Return>", lambda e: confirm())

    def _rename_tree_item(self, path):
        old_name = os.path.basename(path)
        dialog   = tk.Toplevel(self.root)
        self._set_dark_titlebar(dialog)
        dialog.title("Rename")
        dialog.configure(bg=BG2)
        dialog.geometry("300x110")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="New name:", bg=BG2, fg=FG,
                 font=self.font_ui).pack(anchor="w", padx=20, pady=(16, 4))
        name_var = tk.StringVar(value=old_name)
        entry = tk.Entry(dialog, textvariable=name_var, bg=BG3, fg=FG,
                         insertbackground=ACCENT, relief="flat", font=self.font_ui)
        entry.pack(fill="x", padx=20)
        entry.select_range(0, "end")

        def confirm():
            new_name = name_var.get().strip()
            if not new_name or new_name == old_name:
                dialog.destroy()
                return
            new_path = os.path.join(os.path.dirname(path), new_name)
            try:
                os.rename(path, new_path)
                # Update open tab if this file was open
                if path in self.tab_widgets:
                    w = self.tab_widgets.pop(path)
                    w["label"].config(text=f"  {new_name}  ")
                    self.tab_widgets[new_path] = w
                    for d in (self.tab_cache, self.tab_saved_content):
                        if path in d:
                            d[new_path] = d.pop(path)
                    if self.current_file == path:
                        self.current_file = new_path
                        self._update_breadcrumb()
                self._refresh_tree()
            except Exception as e:
                self._log(f"[rename] error: {e}\n")
            dialog.destroy()

        tk.Button(dialog, text="Rename", bg=ACCENT, fg="#000", relief="flat",
                  font=self.font_ui, cursor="hand2", command=confirm).pack(pady=12)
        dialog.bind("<Return>", lambda e: confirm())

    def _delete_tree_item(self, path):
        if not messagebox.askyesno("Delete",
                                    f"Delete '{os.path.basename(path)}'?",
                                    parent=self.root, icon="warning"):
            return
        try:
            os.remove(path)
            if path in self.tab_widgets:
                self._close_tab(path)
            self._log(f"[deleted] {path}\n")
            self._refresh_tree()
        except Exception as e:
            self._log(f"[delete] error: {e}\n")

    # ── Editor ────────────────────────────────────────────────────────────────
    def _build_editor(self, parent):
        # Tabs bar
        self._build_tabs(parent)

        # Action bar
        action = tk.Frame(parent, bg=BG3, height=30)
        action.pack(fill="x")
        action.pack_propagate(False)

        self.editor_label = tk.Label(action, text="", bg=BG3, fg=FG3,
                                      font=self.font_small)
        self.editor_label.pack(side="left", padx=12)

        tk.Button(action, text="Send to Bob ↗", bg=BG2, fg=ACCENT2, relief="flat",
                  font=self.font_small, cursor="hand2", padx=8,
                  command=self._send_file_context).pack(side="right", padx=4, pady=3)

        # Word wrap toggle
        self._wrap_btn = tk.Button(action, text="≡ Wrap", bg=BG2, fg=FG2,
                                    relief="flat", font=self.font_small,
                                    cursor="hand2", padx=6,
                                    command=self._toggle_wrap)
        self._wrap_btn.pack(side="right", padx=4, pady=3)

        # Run Java button (shown only for .java files in non-Android projects)
        self._run_btn = tk.Button(action, text="▶ Run Java", bg="#0d2818", fg=GREEN,
                                   relief="flat", font=self.font_small,
                                   cursor="hand2", padx=8,
                                   command=self._run_java_file)

        # Export button (Markdown only)
        self._export_btn = tk.Button(action, text="📥 Export", bg=BG2, fg=ACCENT,
                                      relief="flat", font=self.font_small,
                                      cursor="hand2", padx=8,
                                      command=self._show_export_menu)
        
        # Preview button (Markdown only)
        self._preview_btn = tk.Button(action, text="👁 Preview", bg=BG2, fg=ACCENT2,
                                       relief="flat", font=self.font_small,
                                       cursor="hand2", padx=8,
                                       command=self._show_md_preview)
        # NOT packed initially — shown by _update_run_btn()

        # Horizontal scrollbar
        h_sb = ttk.Scrollbar(parent, orient="horizontal",
                              style="Dark.Horizontal.TScrollbar")
        h_sb.pack(side="bottom", fill="x")

        # Editor row
        row = tk.Frame(parent, bg=BG)
        row.pack(fill="both", expand=True)
        self._editor_row = row

        # Line numbers
        linenos_host = tk.Frame(row, bg=BG2, width=52)
        linenos_host.pack(side="left", fill="y")
        linenos_host.pack_propagate(False)
        self.linenos = tk.Text(
            linenos_host, bg=BG2, fg=FG3, font=self.font_mono,
            width=4, relief="flat", bd=0, state="disabled", padx=6, pady=12,
            highlightthickness=0, highlightbackground=BG2, highlightcolor=BG2,
            selectbackground=BG2, selectforeground=FG3,
            insertbackground=BG2, cursor="arrow"
        )
        self.linenos.pack(fill="both", expand=True)

        self.bracket_canvas = tk.Canvas(
            row, bg=BG2, width=12, highlightthickness=0, bd=0
        )
        self.bracket_canvas.pack(side="left", fill="y")
        tk.Frame(row, bg=BORDER, width=1).pack(side="left", fill="y")

        v_sb = ttk.Scrollbar(row, style="Dark.Vertical.TScrollbar")
        v_sb.pack(side="right", fill="y")

        self.editor = tk.Text(
            row, bg=BG, fg=FG, insertbackground=ACCENT,
            font=self.font_mono, relief="flat", bd=0,
            padx=16, pady=12, selectbackground="#264f78",
            undo=True, wrap="none",
            highlightthickness=0, highlightbackground=BG, highlightcolor=BG,
            yscrollcommand=lambda f, l: self._on_yscroll(f, l, v_sb),
            xscrollcommand=h_sb.set
        )
        self.editor.pack(fill="both", expand=True)
        v_sb.config(command=self.editor.yview)
        h_sb.config(command=self.editor.xview)

        # Configure editor tags
        self.editor.tag_configure("current_line", background="#1e2632")
        self.editor.tag_configure("find_match",   background="#2d4a1e", foreground=FG)
        self.editor.tag_configure("find_current", background=AMBER,     foreground=BG)
        self.editor.tag_configure("lint_err",     background="#451a1a", underline=True, underlinefg=RED)

        # Bindings
        self.editor.bind("<KeyRelease>",      self._on_editor_key)
        self.editor.bind("<MouseWheel>",      self._on_mousewheel)
        self.editor.bind("<ButtonRelease-1>", self._on_editor_click)
        self.editor.bind("<KeyPress>",        self._on_editor_keypress)
        self.editor.bind("<ButtonPress-1>",   self._highlight_current_line)
        self.linenos.bind("<MouseWheel>",     self._on_mousewheel)

        # Find bar (floating overlay on the editor row)
        self._build_find_bar(row)

        # Welcome screen (overlay on editor row when no file is open)
        self._build_welcome_screen(row)

    def _on_yscroll(self, first, last, scrollbar):
        scrollbar.set(first, last)
        self.linenos.yview_moveto(first)
        self.root.after(10, self._draw_bracket_guides)
        self._hide_autocomplete()

    def _on_editor_key(self, event):
        self._highlight_current_line()
        self._draw_bracket_guides()
        self._update_linenos()
        self._update_line_col()
        
        # Trigger lint check (debounced)
        self._trigger_lint()
        
        # Autocomplete triggers
        if event.char == "." or (event.state & 0x4 and event.keysym == "space"): # Ctrl+Space
            self._show_autocomplete()
        elif self._ac_dlg:
            if event.keysym in ("Up", "Down", "Return", "Escape", "Tab"):
                # Handled by _on_ac_key properly
                pass
            else:
                self._update_autocomplete()

    def _on_editor_click(self, event):
        self._highlight_current_line()
        self._on_cursor_move()
        self._hide_autocomplete()

    def _on_editor_keypress(self, event):
        # Intercept keys if autocomplete is open
        if self._ac_dlg:
            if event.keysym == "Up":
                idx = self._ac_list.curselection()
                if idx:
                    self._ac_list.selection_clear(idx)
                    self._ac_list.selection_set(max(0, idx[0]-1))
                    self._ac_list.see(max(0, idx[0]-1))
                return "break"
            if event.keysym == "Down":
                idx = self._ac_list.curselection()
                if not idx: self._ac_list.selection_set(0)
                else:
                    self._ac_list.selection_clear(idx)
                    self._ac_list.selection_set(min(self._ac_list.size()-1, idx[0]+1))
                    self._ac_list.see(min(self._ac_list.size()-1, idx[0]+1))
                return "break"
            if event.keysym in ("Return", "Tab"):
                self._commit_autocomplete()
                return "break"
            if event.keysym == "Escape":
                self._hide_autocomplete()
                return "break"
        
        self._highlight_current_line()

        # Auto-closing pairs
        pairs = {"{": "}", "[": "]", "(": ")", '"': '"', "'": "'"}
        closing = {"}", "]", ")", '"', "'"}
        
        char = event.char
        if char in pairs:
            # Check if we should insert the pair
            self.editor.insert("insert", char + pairs[char])
            self.editor.mark_set("insert", "insert-1c")
            return "break"
        elif char in closing:
            # Overtype logic: if next char is the closing one, just move forward
            try:
                next_char = self.editor.get("insert", "insert+1c")
                if next_char == char:
                    self.editor.mark_set("insert", "insert+1c")
                    return "break"
            except:
                pass

        # Auto-indent on Return
        if event.keysym == "Return":
            line_idx = self.editor.index("insert").split(".")[0]
            line_text = self.editor.get(f"{line_idx}.0", "insert")
            whitespace = re.match(r"^\s*", line_text).group(0)
            
            # Simple brace-aware indent
            if line_text.strip().endswith("{"):
                whitespace += "    " # 4 spaces
            
            self.editor.insert("insert", "\n" + whitespace)
            self.editor.see("insert")
            return "break"

    def _lint_file(self, path):
        if not path.endswith(".java"):
            return
        self.editor.tag_remove("lint_err", "1.0", "end")
        try:
            import subprocess
            res = subprocess.run(["javac", path], capture_output=True, text=True)
            if res.returncode != 0:
                for line in res.stderr.splitlines():
                    if ":" in line:
                        parts = line.split(":")
                        if len(parts) > 1 and parts[1].isdigit():
                            ln = parts[1]
                            self.editor.tag_add("lint_err", f"{ln}.0", f"{ln}.end")
        except: pass

    def _on_key_release(self, event):
        self._highlight_current_line()
        self._draw_bracket_guides()
        self._update_linenos()

    def _on_key_press(self, event):
        if event.keysym in ("Return", "BackSpace", "Delete"):
            self.root.after(50, self._on_cursor_move)

    def _on_cursor_move(self, event=None):
        self._highlight_current_line()
        self._draw_bracket_guides()


    # ── Welcome screen ─────────────────────────────────────────────────────────
    def _build_welcome_screen(self, row):
        self._welcome = tk.Frame(row, bg=BG)
        # Content
        inner = tk.Frame(self._welcome, bg=BG)
        inner.place(relx=0.5, rely=0.5, anchor="center")

        tk.Label(inner, text="🤖", bg=BG, fg=FG,
                 font=self.font_icon).pack(pady=(0, 8))
        tk.Label(inner, text="Bob's Studio", bg=BG, fg=ACCENT2,
                 font=self.font_title).pack()
        tk.Label(inner, text="Open a file from the explorer\nor ask Bob to write something.",
                 bg=BG, fg=FG2, font=self.font_ui,
                 justify="center").pack(pady=(8, 20))

        shortcuts = [
            ("Ctrl+S",       "Save current file"),
            ("Ctrl+W",       "Close tab"),
            ("Ctrl+F",       "Find in file"),
            ("Enter",        "Send message to Bob"),
            ("Shift+Enter",  "Newline in chat"),
        ]
        for key, desc in shortcuts:
            row_f = tk.Frame(inner, bg=BG)
            row_f.pack(fill="x", pady=1)
            tk.Label(row_f, text=key, bg=BG3, fg=ACCENT, font=self.font_small,
                     padx=6, pady=2, width=14, anchor="e").pack(side="left")
            tk.Label(row_f, text=f"  {desc}", bg=BG, fg=FG2,
                     font=self.font_small).pack(side="left")

        self._show_welcome()

    def _show_welcome(self):
        self._welcome.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        self._welcome.lift()

    def _hide_welcome(self):
        self._welcome.place_forget()

    def _refresh_project_list(self):
        for w in self.project_list_frame.winfo_children():
            w.destroy()
        if not os.path.exists(WORKSPACE): return
        dirs = [d for d in os.listdir(WORKSPACE) if os.path.isdir(os.path.join(WORKSPACE, d)) and d != ".idea"]
        for d in dirs:
            # Try to get type from metadata
            p_type = "Standard"
            meta_path = os.path.join(WORKSPACE, d, ".bob_meta.json")
            if os.path.exists(meta_path):
                try:
                    with open(meta_path, encoding="utf-8") as f:
                        m = json.load(f)
                        p_type = m.get("type", "Standard")
                        # Format type nicely
                        if p_type == "Professional Report": p_type = "report"
                        if p_type == "Presentation Deck": p_type = "presentation"
                        if p_type == "Android App": p_type = "android"
                except: pass
            
            display_name = f"{d} ({p_type})"
            btn = tk.Button(self.project_list_frame, text=display_name,
                             bg=BG2, fg=FG, activebackground=BG3,
                             activeforeground=ACCENT, font=self.font_ui,
                             relief="flat", cursor="hand2", padx=20, pady=10,
                             anchor="w", command=lambda d=d: self._switch_project(d))
            btn.pack(fill="x", pady=2)

    # ── Find bar ───────────────────────────────────────────────────────────────
    def _build_find_bar(self, row):
        bar = tk.Frame(row, bg=BG3, relief="flat", bd=0)
        tk.Frame(bar, bg=ACCENT, width=2).pack(side="left", fill="y")
        inner = tk.Frame(bar, bg=BG3)
        inner.pack(side="left", fill="both", expand=True, padx=6, pady=4)

        self._find_var = tk.StringVar()
        self._find_var.trace_add("write", lambda *_: self._do_find_highlight())
        self._find_entry = tk.Entry(inner, textvariable=self._find_var,
                                     bg=BG2, fg=FG, insertbackground=ACCENT,
                                     relief="flat", bd=0, font=self.font_ui, width=18,
                                     highlightthickness=1,
                                     highlightbackground=BORDER,
                                     highlightcolor=ACCENT)
        self._find_entry.pack(side="left", padx=(0, 6), ipady=2)

        self._find_count = tk.Label(inner, text="", bg=BG3, fg=FG2,
                                     font=self.font_small, width=12, anchor="w")
        self._find_count.pack(side="left", padx=(0, 4))

        for txt, cmd in [("↑", lambda: self._do_find("prev")),
                          ("↓", lambda: self._do_find("next"))]:
            b = tk.Button(inner, text=txt, bg=BG2, fg=FG, relief="flat",
                          font=self.font_small, cursor="hand2", padx=4,
                          command=cmd)
            b.pack(side="left", padx=1)

        close = tk.Button(inner, text="×", bg=BG3, fg=FG2, relief="flat",
                           font=self.font_small, cursor="hand2", padx=4,
                           command=self._toggle_find_bar)
        close.pack(side="left", padx=(4, 0))

        self._find_entry.bind("<Return>",       lambda e: self._do_find("next"))
        self._find_entry.bind("<Shift-Return>", lambda e: self._do_find("prev"))
        self._find_entry.bind("<Escape>",       lambda e: self._toggle_find_bar())

        self._find_bar = bar

    def _toggle_find_bar(self):
        if self._find_bar_visible:
            self._find_bar.place_forget()
            self._find_bar_visible = False
            self.editor.tag_remove("find_match",   "1.0", "end")
            self.editor.tag_remove("find_current", "1.0", "end")
            self.editor.focus_set()
        else:
            self._find_bar.place(relx=1.0, rely=0.0, anchor="ne", width=340, height=34)
            self._find_bar.lift()
            self._find_bar_visible = True
            self._find_entry.focus_set()
            self._find_entry.select_range(0, "end")

    def _do_find_highlight(self):
        self.editor.tag_remove("find_match",   "1.0", "end")
        self.editor.tag_remove("find_current", "1.0", "end")
        query = self._find_var.get()
        if not query:
            self._find_count.config(text="")
            return
        start = "1.0"
        count = 0
        while True:
            pos = self.editor.search(query, start, "end", nocase=True)
            if not pos:
                break
            end = f"{pos}+{len(query)}c"
            self.editor.tag_add("find_match", pos, end)
            start = end
            count += 1
        label = f"{count} match{'es' if count != 1 else ''}" if count else "no match"
        self._find_count.config(text=label)

    def _do_find(self, direction="next"):
        query = self._find_var.get()
        if not query:
            return
        if direction == "next":
            pos = self.editor.search(query, "insert+1c", "end", nocase=True)
            if not pos:
                pos = self.editor.search(query, "1.0", "end", nocase=True)
        else:
            pos = self.editor.search(query, "insert", "1.0", nocase=True, backwards=True)
            if not pos:
                pos = self.editor.search(query, "end", "1.0", nocase=True, backwards=True)
        if pos:
            end = f"{pos}+{len(query)}c"
            self.editor.tag_remove("find_current", "1.0", "end")
            self.editor.tag_add("find_current", pos, end)
            self.editor.mark_set("insert", pos)
            self.editor.see(pos)

    # ── Tabs ──────────────────────────────────────────────────────────────────
    def _build_tabs(self, parent):
        self._tabs_frame = tk.Frame(parent, bg=BG2, height=34)
        self._tabs_frame.pack(fill="x")
        self._tabs_frame.pack_propagate(False)
        self.tab_widgets = {}

    def _open_tab(self, path):
        if path in self.tab_widgets:
            self._activate_tab(path)
            return
        basename = os.path.basename(path)

        outer = tk.Frame(self._tabs_frame, bg=BG2)
        outer.pack(side="left", fill="y")

        content = tk.Frame(outer, bg=BG2)
        content.pack(side="top", fill="both", expand=True)
        tk.Frame(content, bg=BORDER, width=1).pack(side="left", fill="y")

        lbl = tk.Label(content, text=f"  {basename}  ",
                        bg=BG2, fg=FG2, font=self.font_small,
                        cursor="hand2", pady=8)
        lbl.pack(side="left")
        close_lbl = tk.Label(content, text="×",
                              bg=BG2, fg=FG3, font=self.font_small,
                              cursor="hand2", padx=6, pady=8)
        close_lbl.pack(side="left")
        tk.Frame(content, bg=BORDER, width=1).pack(side="right", fill="y")

        accent = tk.Frame(outer, bg=BG2, height=2)
        accent.pack(side="bottom", fill="x")

        # Drag-or-click on label
        lbl.bind("<ButtonPress-1>",   lambda e, p=path: self._start_tab_drag(e, p))
        lbl.bind("<B1-Motion>",       lambda e: self._on_tab_drag(e))
        lbl.bind("<ButtonRelease-1>", lambda e, p=path: self._stop_tab_drag(e, p))
        # Clicking content area switches
        content.bind("<Button-1>", lambda e, p=path: self._switch_tab(p))
        close_lbl.bind("<Button-1>", lambda e, p=path: self._close_tab(p))
        close_lbl.bind("<Enter>",    lambda e: close_lbl.config(fg=FG))
        close_lbl.bind("<Leave>",    lambda e, p=path:
                        close_lbl.config(fg=FG2 if self.current_file == p else FG3))

        self.tab_widgets[path] = {
            "outer":   outer,
            "content": content,
            "label":   lbl,
            "close":   close_lbl,
            "accent":  accent,
        }
        self._activate_tab(path)

    def _activate_tab(self, path):
        for w in self.tab_widgets.values():
            w["outer"].config(bg=BG2)
            w["content"].config(bg=BG2)
            w["label"].config(bg=BG2, fg=FG2)
            w["close"].config(bg=BG2, fg=FG3)
            w["accent"].config(bg=BG2)
        if path in self.tab_widgets:
            w = self.tab_widgets[path]
            w["outer"].config(bg=BG3)
            w["content"].config(bg=BG3)
            w["label"].config(bg=BG3, fg=FG)
            w["close"].config(bg=BG3, fg=FG2)
            w["accent"].config(bg=ACCENT)

    def _switch_tab(self, path):
        # Save current content to cache before leaving
        if self.current_file and self.current_file != path:
            self.tab_cache[self.current_file] = self.editor.get("1.0", "end-1c")
        self._activate_tab(path)
        self.current_file = path
        # Load from cache (avoids disk re-read, preserves unsaved edits)
        if path in self.tab_cache:
            self.editor.config(state="normal")
            self.editor.delete("1.0", "end")
            self.editor.insert("1.0", self.tab_cache[path])
            self._update_linenos()
        else:
            self._load_file_content(path)
        self._update_breadcrumb()
        self._update_status()
        self._update_token_count()
        self.root.after(80, self._highlight_editor)
        self.root.after(150, self._highlight_current_file_in_tree)

    def _close_tab(self, path):
        if path not in self.tab_widgets:
            return
        self.tab_widgets[path]["outer"].destroy()
        del self.tab_widgets[path]
        self.tab_cache.pop(path, None)
        self.tab_saved_content.pop(path, None)

        if self.current_file == path:
            remaining = list(self.tab_widgets.keys())
            if remaining:
                self._switch_tab(remaining[-1])
            else:
                self.current_file = None
                self.editor.delete("1.0", "end")
                self.editor_label.config(text="")
                self.status_lang.config(text="No file open")
                self.status_line_col.config(text="Ln 1, Col 1")
                self.status_tokens.config(text="")
                self._update_linenos()
                self._show_welcome()

    def _close_active_tab(self):
        if self.current_file:
            self._close_tab(self.current_file)

    # ── Tab drag-drop ─────────────────────────────────────────────────────────
    def _start_tab_drag(self, event, path):
        self._drag_tab_path = path
        self._drag_start_x  = event.x_root
        self._drag_moved    = False

    def _on_tab_drag(self, event):
        if self._drag_tab_path and abs(event.x_root - self._drag_start_x) > 6:
            self._drag_moved = True

    def _stop_tab_drag(self, event, path):
        if not self._drag_tab_path:
            return
        drag_path = self._drag_tab_path
        self._drag_tab_path = None

        if not self._drag_moved:
            # It was a click, not a drag
            self._drag_moved = False
            self._switch_tab(drag_path)
            return

        self._drag_moved = False
        x     = event.x_root
        paths = list(self.tab_widgets.keys())
        old_i = paths.index(drag_path)
        new_i = len(paths) - 1

        for i, p in enumerate(paths):
            outer = self.tab_widgets[p]["outer"]
            if x < outer.winfo_rootx() + outer.winfo_width() // 2:
                new_i = i
                break

        if new_i == old_i:
            return

        paths.pop(old_i)
        paths.insert(new_i, drag_path)
        new_widgets = {p: self.tab_widgets[p] for p in paths}
        for w in self.tab_widgets.values():
            w["outer"].pack_forget()
        self.tab_widgets = new_widgets
        for w in self.tab_widgets.values():
            w["outer"].pack(side="left", fill="y")

    # ── Editor helpers ─────────────────────────────────────────────────────────
    def _load_file(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
            self.tab_cache[path]         = content
            self.tab_saved_content[path] = content
            self.editor.config(state="normal")
            self.editor.delete("1.0", "end")
            self.editor.insert("1.0", content)
            self._update_linenos()
            self._update_breadcrumb()
            self._update_status()
            self._update_token_count()
            self._open_tab(path)
            self._hide_welcome()
            self.root.after(80, self._highlight_editor)
            self.root.after(150, self._highlight_current_file_in_tree)
        except Exception as e:
            self._log(f"[error] {e}\n")

    def _load_file_content(self, path):
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
            self.tab_cache[path] = content
            self.editor.config(state="normal")
            self.editor.delete("1.0", "end")
            self.editor.insert("1.0", content)
            self._update_linenos()
            self.root.after(80, self._highlight_editor)
        except Exception as e:
            self._log(f"[error] {e}\n")

    def _update_breadcrumb(self):
        if not self.current_file:
            self.editor_label.config(text="")
            return
        if self.active_project_path:
            try:
                rel   = os.path.relpath(self.current_file, self.active_project_path)
                crumb = " › ".join(rel.split(os.sep))
                self.editor_label.config(text=crumb)
                return
            except ValueError:
                pass
        self.editor_label.config(text=os.path.basename(self.current_file))

    def _update_linenos(self, _=None):
        content = self.editor.get("1.0", "end-1c")
        lines   = content.count("\n") + 1
        self.linenos.config(state="normal")
        self.linenos.delete("1.0", "end")
        self.linenos.insert("1.0", "\n".join(str(i) for i in range(1, lines + 1)))
        self.linenos.config(state="disabled")

    def _sync_linenos(self):
        self.linenos.yview_moveto(self.editor.yview()[0])

    def _highlight_current_line(self, event=None):
        self.editor.tag_remove("current_line", "1.0", "end")
        if self.current_file:
            self.editor.tag_add("current_line",
                                 "insert linestart", "insert lineend+1c")
        self.root.after(10, self._draw_bracket_guides)

    def _update_token_count(self):
        text = self.editor.get("1.0", "end-1c")
        count = len(text.split())
        self.status_bar.config(text=f"~{count} tok")

    def _draw_bracket_guides(self):
        if not hasattr(self, "bracket_canvas"): return
        self.bracket_canvas.delete("bracket_line")
        if not self.current_file: return
        
        text = self.editor.get("1.0", "end-1c")
        if not text: return
        
        try:
            insert_idx = self.editor.index("insert")
            insert_pos = len(self.editor.get("1.0", insert_idx))
        except Exception:
            return
            
        stack = []
        start_pos, end_pos = -1, -1
        
        for i, char in enumerate(text):
            if char == '{':
                stack.append(i)
            elif char == '}':
                if stack:
                    opener = stack.pop()
                    if opener <= insert_pos <= i:
                        if start_pos == -1 or opener > start_pos:
                            start_pos = opener
                            end_pos = i
                            
        if start_pos != -1 and end_pos != -1:
            start_line = text.count('\n', 0, start_pos) + 1
            end_line = text.count('\n', 0, end_pos) + 1
            
            top_idx = self.editor.index("@0,0")
            btm_idx = self.editor.index(f"@0,{self.editor.winfo_height()}")
            
            top_line = int(top_idx.split('.')[0])
            btm_line = int(btm_idx.split('.')[0])
            
            y1, y2 = -1, -1
            
            if top_line <= start_line <= btm_line:
                bbox = self.editor.bbox(f"{start_line}.0")
                if bbox: y1 = bbox[1] + 14
            elif start_line < top_line:
                y1 = 0
                
            if top_line <= end_line <= btm_line:
                bbox = self.editor.bbox(f"{end_line}.0")
                if bbox: y2 = bbox[1] + 4
            elif end_line > btm_line:
                y2 = self.editor.winfo_height()
                
            if y1 != -1 and y2 != -1 and y2 > y1:
                self.bracket_canvas.create_line(
                    6, y1, 6, y2,
                    fill="#58a6ff", width=2, tags="bracket_line"
                )

    def _on_editor_key(self, event=None):
        self._update_linenos()
        self._sync_linenos()
        self._stop_phase(silent=True)
        self._schedule_highlight()
        self._highlight_current_line()
        self._update_token_count()
        self._check_unsaved_status()

    def _on_editor_click(self, event=None):
        self._update_status()
        self._highlight_current_line()

    def _on_mousewheel(self, event):
        self.editor.yview_scroll(int(-1 * (event.delta / 120)), "units")
        return "break"

    def _update_status(self, event=None):
        if not self.current_file:
            return
        pos       = self.editor.index("insert")
        line, col = pos.split(".")
        self.status_line_col.config(text=f"Ln {line}, Col {int(col)+1}")
        ext  = os.path.splitext(self.current_file)[1].lower()
        lang = {
            ".java":   "Java",     ".xml":  "XML",      ".py":  "Python",
            ".gradle": "Groovy",   ".kt":   "Kotlin",   ".json":"JSON",
            ".md":     "Markdown", ".txt":  "Plain Text",".js": "JavaScript",
            ".html":   "HTML",     ".css":  "CSS",       ".ts": "TypeScript",
            ".cpp":    "C++",      ".c":    "C",         ".h":  "C/C++ Header",
        }.get(ext, ext.lstrip(".").upper() or "Plain Text")
        self.status_lang.config(text=lang)
        self._update_run_btn()

    def _update_token_count(self):
        if not self.current_file:
            self.status_tokens.config(text="")
            return
        content = self.editor.get("1.0", "end-1c")
        tokens  = max(1, round(len(content) / 3.5))
        label   = f"~{tokens//1000}k tok" if tokens >= 1000 else f"~{tokens} tok"
        self.status_tokens.config(text=label)

    def _toggle_wrap(self):
        new_mode = "word" if self.editor.cget("wrap") == "none" else "none"
        self.editor.config(wrap=new_mode)
        self._wrap_btn.config(
            text="≡ Wrap ON" if new_mode == "word" else "≡ Wrap",
            fg=GREEN if new_mode == "word" else FG2
        )

    def _log(self, text, tag=None):
        self.log_queue.put((text, tag))

    def _check_unsaved_status(self):
        """Check if the current editor content differs from the last saved state."""
        if not self.current_file:
            return
        
        current_text = self.editor.get("1.0", "end-1c")
        saved_text   = self.tab_saved_content.get(self.current_file, "")
        
        is_dirty = (current_text != saved_text)
        
        # Update tab label
        if self.current_file in self.tab_widgets:
            w = self.tab_widgets[self.current_file]
            fname = os.path.basename(self.current_file)
            prefix = "● " if is_dirty else ""
            w["label"].config(text=f"{prefix}{fname}")

    def _save_file(self):
        if not self.current_file:
            self._log("[warn] no file open\n")
            return
        try:
            content = self.editor.get("1.0", "end-1c")
            with open(self.current_file, "w", encoding="utf-8") as f:
                f.write(content)
            self.tab_saved_content[self.current_file] = content
            self._check_unsaved_status() # Refresh tab label (remove dot)
            self._log(f"[editor] saved {self.current_file}\n")
        except Exception as e:
            self._log(f"[editor] save failed: {e}\n", RED)
        self._trigger_lint()

    def _send_file_context(self):
        if not self.current_file:
            self._log("[warn] no file open\n")
            return
            
        user_text = self.chat_input.get("1.0", "end-1c").strip()
        if not user_text:
            user_text = "What do you think about this file?"
            
        self.chat_input.delete("1.0", "end")
        content = self.editor.get("1.0", "end-1c")
        fname   = os.path.basename(self.current_file)
        msg     = f"{user_text}\n\n[Attached File: `{fname}`]\n```\n{content[:3000]}\n```"
        
        self._append_chat("You", msg, ACCENT)
        self.chat_history.append({"role": "user", "content": msg})
        self._save_context()
        self._run_bob(msg, inject=False)

    # ── Syntax highlighting ────────────────────────────────────────────────────
    def _schedule_highlight(self):
        if self._highlight_job:
            self.root.after_cancel(self._highlight_job)
        self._highlight_job = self.root.after(500, self._highlight_editor)

    def _highlight_editor(self):
        try:
            from pygments import lex
            from pygments.lexers import get_lexer_for_filename
            from pygments.token import Token
        except ImportError:
            if not getattr(self, "_pygments_warned", False):
                self._pygments_warned = True
                self._log("[highlight] run  pip install pygments  to enable syntax highlighting\n")
            return
        try:
            if not self.current_file:
                return
            content = self.editor.get("1.0", "end-1c")
            try:
                lexer = get_lexer_for_filename(self.current_file)
            except Exception:
                return

            token_colors = {
                Token.Keyword:             "#cc99cd",
                Token.Keyword.Declaration: "#cc99cd",
                Token.Keyword.Type:        "#cc99cd",
                Token.Name.Function:       "#6fb3d2",
                Token.Name.Class:          "#6fb3d2",
                Token.String:              "#7ec699",
                Token.String.Double:       "#7ec699",
                Token.Comment:             "#636d83",
                Token.Comment.Single:      "#636d83",
                Token.Number:              "#f08d49",
                Token.Operator:            "#a9b7c6",
                Token.Punctuation:         "#a9b7c6",
            }
            for tag in self.editor.tag_names():
                if tag.startswith("tok_"):
                    self.editor.tag_remove(tag, "1.0", "end")
            pos = 0
            for ttype, value in lex(content, lexer):
                start = f"1.0+{pos}c"
                end   = f"1.0+{pos+len(value)}c"
                for token_type, color in token_colors.items():
                    if ttype in token_type or ttype == token_type:
                        tag = f"tok_{token_type}"
                        self.editor.tag_configure(tag, foreground=color)
                        self.editor.tag_add(tag, start, end)
                        break
                pos += len(value)
        except Exception:
            pass  # suppress runtime highlighting errors silently

    # ── Gradle build ───────────────────────────────────────────────────────────
    def _update_build_btn(self):
        if self.android_package:
            self._build_btn.pack(side="left", padx=(0, 8), pady=10)
        else:
            self._build_btn.pack_forget()

    def _trigger_lint(self):
        """Schedule a background lint check after a delay."""
        _path = self.current_file
        if not _path or not _path.endswith(".java"):
            return
        if self._last_lint_job:
            self.root.after_cancel(self._last_lint_job)
        self._last_lint_job = self.root.after(1000, lambda: threading.Thread(
            target=self._run_lint, args=(_path,), daemon=True).start())

    def _run_lint(self, path):
        if not self._javac_exe:
            self._java_exe, self._javac_exe = _pick_jdk()
        if not self._javac_exe:
            return

        try:
            # We use a temporary directory for linting to avoid messing with BOB_OUT
            temp_out = os.path.join(self.active_project_path, ".bob_lint")
            os.makedirs(temp_out, exist_ok=True)
            
            # Simple check run
            res = subprocess.run(
                [self._javac_exe, "-d", temp_out, "-Xlint:none", "-proc:none", path],
                capture_output=True, text=True, cwd=self.active_project_path
            )
            
            found = []
            if res.returncode != 0:
                # regex to parse: Filename.java:Line: error: Message
                pattern = re.compile(r"^.*?\.java:(\d+): (?:error|warning): (.*)$")
                for line in res.stderr.splitlines():
                    m = pattern.match(line)
                    if m:
                        line_no = int(m.group(1))
                        msg = m.group(2)
                        found.append((line_no, msg))
            
            self.lint_errors[path] = found
            self.root.after(0, self._refresh_lint_markers)
        except Exception:
            pass

    def _refresh_lint_markers(self):
        if not self.current_file: return
        self.editor.tag_remove("lint_err", "1.0", "end")
        errors = self.lint_errors.get(self.current_file, [])
        for line_no, msg in errors:
            start = f"{line_no}.0"
            end = f"{line_no}.end"
            self.editor.tag_add("lint_err", start, end)
        self._on_cursor_move()

    def _on_cursor_move(self, _event=None):
        self._update_line_col()
        self.status_error.config(text="")
        if not self.current_file: return
        
        try:
            cur_line = int(self.editor.index("insert").split(".")[0])
            errors = self.lint_errors.get(self.current_file, [])
            for ln, msg in errors:
                if ln == cur_line:
                    self.status_error.config(text=f"⚠ {msg}")
                    break
        except Exception:
            pass

    # ── Java runner ────────────────────────────────────────────────────────────
    def _update_run_btn(self):
        """Show ▶ Run Java button only for .java files in non-Android projects."""
        if (self.current_file
                and self.current_file.endswith(".java")
                and not self.android_package):
            self._run_btn.pack(side="right", padx=4, pady=3)
        else:
            self._run_btn.pack_forget()

    def _run_java_file(self):
        if not self.current_file or not self.current_file.endswith(".java"):
            return

        # Lazy JDK detection
        if not self._java_exe:
            self._java_exe, self._javac_exe = _pick_jdk()
            if not self._java_exe:
                self._log(
                    "[java] ❌ No JDK with javac found.\n"
                    "[java]   Install a JDK and set JAVA_HOME, or add java/javac to PATH.\n"
                    "[java]   Checked: Program Files\\Java, Eclipse Adoptium, Microsoft, "
                    "Zulu, Corretto, BellSoft...\n",
                    "diff_del"
                )
                return
            self._log(f"[java] using JDK: {self._java_exe}\n", "diff_info")

        # Auto-save before compiling
        self._save_file()

        src_file     = self.current_file
        project_root = self.active_project_path
        out_dir      = os.path.join(project_root, ".bob_out")
        os.makedirs(out_dir, exist_ok=True)


        # Collect ALL .java files in the project to compile together
        all_java = []
        skip_dirs = {".bob_out", "build", ".gradle", ".idea", ".git"}
        for root, dirs, files in os.walk(project_root):
            dirs[:] = [d for d in dirs
                       if not d.startswith(".") and d not in skip_dirs]
            for f in files:
                if f.endswith(".java"):
                    all_java.append(os.path.join(root, f))
                    
        # Auto-correct filenames to match public class names to prevent strict javac errors
        for i, java_file in enumerate(all_java):
            try:
                with open(java_file, encoding="utf-8") as f:
                    content = f.read()
                m = re.search(r'\bpublic\s+(?:final\s+)?(?:abstract\s+)?class\s+([A-Za-z0-9_]+)', content)
                if m:
                    expected = f"{m.group(1)}.java"
                    actual = os.path.basename(java_file)
                    if expected != actual:
                        new_path = os.path.join(os.path.dirname(java_file), expected)
                        if expected.lower() == actual.lower():
                            os.rename(java_file, java_file + ".tmp")
                            os.rename(java_file + ".tmp", new_path)
                        else:
                            os.rename(java_file, new_path)
                            
                        self._log(f"[java] auto-renamed {actual} -> {expected}\n", "diff_info")
                        all_java[i] = new_path
                        
                        if java_file == self.current_file:
                            self.current_file = new_path
                            if java_file in self.tab_widgets:
                                self.tab_widgets[new_path] = self.tab_widgets.pop(java_file)
                                self.tab_cache[new_path] = self.tab_cache.pop(java_file)
                                self.tab_saved_content[new_path] = self.tab_saved_content.pop(java_file)
                                self.tab_widgets[new_path]["label"].config(text=f"  {expected}  ")
                            self._update_breadcrumb()
                            
                        # Refresh explorer tree if visible
                        self.root.after(100, self._refresh_tree)
            except Exception:
                pass
                
        # Detect package + class name from the (now potentially renamed) active file
        src_file = self.current_file
        package    = ""
        class_name = os.path.splitext(os.path.basename(src_file))[0]
        try:
            with open(src_file, encoding="utf-8") as f:
                for line in f:
                    stripped = line.strip()
                    if stripped.startswith("package "):
                        package = stripped.split()[1].rstrip(";")
                        break
        except Exception:
            pass
        full_class = f"{package}.{class_name}" if package else class_name

        # Detect if the program needs stdin (Scanner, BufferedReader, System.in)
        needs_stdin = False
        try:
            with open(src_file, encoding="utf-8") as f:
                src_text = f.read()
            needs_stdin = any(kw in src_text for kw in
                              ("Scanner", "System.in", "BufferedReader", "InputStreamReader"))
        except Exception:
            pass

        def run_thread():
            self._log(f"\n[java] compiling {len(all_java)} file(s)...\n")
            try:
                result = subprocess.run(
                    [self._javac_exe, "-d", out_dir, "-encoding", "UTF-8"] + all_java,
                    capture_output=True, text=True, cwd=project_root
                )
                if result.returncode != 0:
                    self._log("[java] ❌ Compile error:\n", "diff_del")
                    self._log(result.stderr, "diff_del")
                    return

                self._log(f"[java] ✓ Compiled  —  running {full_class}\n", "diff_add")

                if needs_stdin:
                    # Interactive program — launch in a new CMD window
                    self._log(
                        "[java] ℹ Interactive program (Scanner/stdin) — opening terminal window\n",
                        "diff_info"
                    )
                    # Use CREATE_NEW_CONSOLE (flag 0x10) to safely spawn a new terminal window
                    # without dealing with horrible cmd /k quoting rules.
                    CREATE_NEW_CONSOLE = 0x00000010
                    cmd_args = ["cmd.exe", "/c", self._java_exe, "-cp", out_dir, full_class, "&", "pause"]
                    subprocess.Popen(
                        cmd_args,
                        cwd=project_root,
                        creationflags=CREATE_NEW_CONSOLE
                    )
                else:
                    self._log("[java] " + "─" * 48 + "\n")
                    proc = subprocess.Popen(
                        [self._java_exe, "-cp", out_dir, full_class],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, cwd=project_root
                    )
                    for line in proc.stdout:
                        self._log(line)
                    proc.wait()
                    self._log("[java] " + "─" * 48 + "\n")
                    if proc.returncode == 0:
                        self._log(f"[java] ✓ Process exited cleanly (code 0)\n", "diff_add")
                    else:
                        self._log(f"[java] ❌ Process exited with code {proc.returncode}\n",
                                  "diff_del")
            except Exception as e:
                self._log(f"[java] error: {e}\n", "diff_del")

        threading.Thread(target=run_thread, daemon=True).start()

    def _run_gradle_build(self):
        if not self.active_project_path:
            return
        gradlew = os.path.join(self.active_project_path, "gradlew.bat")
        if not os.path.exists(gradlew):
            self._log("[build] gradlew.bat not found — scaffold an Android project first\n")
            return

        def build_thread():
            self._log("[build] starting assembleDebug...\n")
            try:
                proc = subprocess.Popen(
                    [gradlew, "assembleDebug", "--console=plain"],
                    cwd=self.active_project_path,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True, shell=True
                )
                for line in proc.stdout:
                    self._log(line)
                proc.wait()
                tag = "diff_add" if proc.returncode == 0 else "diff_del"
                msg = "[build] ✓ BUILD SUCCESSFUL\n" if proc.returncode == 0 \
                      else f"[build] ✗ BUILD FAILED (exit {proc.returncode})\n"
                self._log(msg, tag)
            except Exception as e:
                self._log(f"[build] error: {e}\n")

        threading.Thread(target=build_thread, daemon=True).start()

    # ── Chat ──────────────────────────────────────────────────────────────────
    def _build_chat(self, parent):
        hdr = tk.Frame(parent, bg=BG2)
        hdr.pack(fill="x", padx=12, pady=(10, 0))
        tk.Label(hdr, text="Bob", bg=BG2, fg=BOB_CLR,
                 font=self.font_title).pack(side="left")
        self.status_dot = tk.Label(hdr, text="●", bg=BG2, fg=GREEN, font=self.font_small)
        self.status_dot.pack(side="left", padx=6)
        self.thinking_label = tk.Label(hdr, text="", bg=BG2, fg=AMBER, font=self.font_small)
        self.thinking_label.pack(side="left", padx=4)
        
        # Agent Mode Indicator
        self.agent_label = tk.Label(hdr, text="(Standard)", bg=BG2, fg=FG3, font=self.font_small)
        self.agent_label.pack(side="right", padx=12)
        tk.Frame(parent, bg=BORDER, height=1).pack(fill="x", pady=6)

        self.plan_bar = tk.Frame(parent, bg="#1a2030")
        tk.Button(self.plan_bar, text="Approve & Execute", bg=GREEN, fg="#000",
                  relief="flat", font=self.font_small, cursor="hand2",
                  command=self._approve_plan).pack(side="left", padx=8, pady=6)
        tk.Button(self.plan_bar, text="Discard", bg=RED, fg="#fff",
                  relief="flat", font=self.font_small, cursor="hand2",
                  command=self._discard_plan).pack(side="left", pady=6)

        inp = tk.Frame(parent, bg=BG3)
        inp.pack(side="bottom", fill="x", padx=8, pady=8)
        btn_row = tk.Frame(inp, bg=BG3)
        btn_row.pack(fill="x", padx=4, pady=4)
        tk.Label(btn_row, text="Enter to send  |  Shift+Enter newline",
                 bg=BG3, fg=FG2, font=self.font_small).pack(side="left")
        self.send_btn = tk.Button(btn_row, text="Send", bg=ACCENT2, fg="#000",
                                   relief="flat", font=self.font_small,
                                   cursor="hand2", padx=10, command=self._send_message)
        self.send_btn.pack(side="right")
        
        self.stop_btn = tk.Button(btn_row, text="Stop", bg=RED, fg="#fff",
                                   relief="flat", font=self.font_small,
                                   cursor="hand2", padx=10, command=self._stop_generating)
        # Hidden by default
        tk.Frame(inp, bg=BORDER, height=1).pack(fill="x")
        self.chat_input = tk.Text(
            inp, bg=BG3, fg=FG, insertbackground=ACCENT,
            font=self.font_ui, relief="flat", bd=0,
            height=3, padx=8, pady=6, wrap="word",
            highlightthickness=0, highlightbackground=BG3, highlightcolor=BG3
        )
        self.chat_input.pack(fill="x")
        self.chat_input.bind("<Return>",       self._on_enter)
        self.chat_input.bind("<Shift-Return>", lambda e: None)
        self.chat_input.focus_set()

        self._chat_wrapper = tk.Frame(parent, bg=BG2)
        self._chat_wrapper.pack(fill="both", expand=True, padx=4)
        chat_sb = ttk.Scrollbar(self._chat_wrapper, style="Dark.Vertical.TScrollbar")
        chat_sb.pack(side="right", fill="y")
        self.chat_display = tk.Text(
            self._chat_wrapper, bg=BG2, fg=FG, font=self.font_ui,
            relief="flat", bd=0, padx=10, pady=8,
            state="disabled", wrap="word",
            highlightthickness=0, highlightbackground=BG2, highlightcolor=BG2,
            spacing1=4, spacing3=4, yscrollcommand=chat_sb.set
        )
        self.chat_display.pack(fill="both", expand=True)
        chat_sb.config(command=self.chat_display.yview)

        self.chat_display.tag_config("you",  foreground=ACCENT,  font=self.font_ui_b)
        self.chat_display.tag_config("bob",  foreground=BOB_CLR, font=self.font_ui_b)
        self.chat_display.tag_config("sys",  foreground=FG2,     font=self.font_small)
        self.chat_display.tag_config("body", foreground=FG)
        self.chat_display.tag_config("thought_header", foreground=FG3, font=self.font_small, spacing1=6)
        self.chat_display.tag_config("thought",        foreground="#6c7993", font=self.font_small, lmargin1=12, lmargin2=12)

        self._append_chat("Bob", "Hey! Create or select a project to get started.", BOB_CLR)

    # ── Terminal ────────────────────────────────────────────────────────
    def _build_terminal(self, parent):
        hdr = tk.Frame(parent, bg=BG2)
        hdr.pack(fill="x")
        tk.Label(hdr, text="TERMINAL", bg=BG2, fg=FG2,
                 font=self.font_small).pack(side="left", padx=12, pady=4)
        tk.Button(hdr, text="Clear", bg=BG2, fg=FG2, relief="flat",
                  font=self.font_small, cursor="hand2",
                  command=self._clear_log).pack(side="right", padx=8)
        tk.Frame(parent, bg=BORDER, height=1).pack(fill="x")
        self.terminal = tk.Text(
            parent, bg="#0d1117", fg="#7ee787",
            font=self.font_mono, relief="flat", bd=0,
            padx=12, pady=8, state="disabled", wrap="word",
            highlightthickness=0, highlightbackground="#0d1117",
            highlightcolor="#0d1117"
        )
        self.terminal.pack(fill="both", expand=True)
        # Diff color tags
        self.terminal.tag_config("timestamp", foreground=FG2)
        self.terminal.tag_config("diff_add",  foreground="#3fb950")
        self.terminal.tag_config("diff_del",  foreground="#f85149")
        self.terminal.tag_config("diff_info", foreground="#58a6ff")
        self.terminal.tag_config("error",     foreground=RED)

    # ─────────────────────────────────────────────────────────────────────────
    #  PROJECT MANAGEMENT
    # ─────────────────────────────────────────────────────────────────────────
    def _refresh_project_list(self):
        projects = get_projects()
        self.project_menu["values"] = projects if projects else ["none"]

    def _new_project(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("New Project")
        dialog.configure(bg=BG2)
        dialog.geometry("400x220")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        tk.Label(dialog, text="Project name:", bg=BG2, fg=FG,
                 font=self.font_ui).pack(anchor="w", padx=20, pady=(20, 4))
        name_var = tk.StringVar()
        tk.Entry(dialog, textvariable=name_var, bg=BG3, fg=FG,
                 insertbackground=ACCENT, relief="flat",
                 font=self.font_ui).pack(fill="x", padx=20)

        is_android = tk.BooleanVar(value=False)
        pkg_frame  = tk.Frame(dialog, bg=BG2)
        pkg_var    = tk.StringVar(value="com.jerson.")

        def toggle_android():
            if is_android.get():
                pkg_frame.pack(fill="x", padx=20, pady=(8, 0))
            else:
                pkg_frame.pack_forget()

        tk.Checkbutton(dialog, text="Android project", variable=is_android,
                       bg=BG2, fg=FG, selectcolor=BG3, activebackground=BG2,
                       activeforeground=FG, font=self.font_ui,
                       command=toggle_android).pack(anchor="w", padx=20, pady=(12, 0))
        tk.Label(pkg_frame, text="Package name:", bg=BG2, fg=FG,
                 font=self.font_ui).pack(anchor="w")
        tk.Entry(pkg_frame, textvariable=pkg_var, bg=BG3, fg=FG,
                 insertbackground=ACCENT, relief="flat",
                 font=self.font_ui).pack(fill="x")

        def confirm():
            name = name_var.get().strip().replace(" ", "-")
            if not name:
                return
            path = os.path.join(WORKSPACE, name)
            os.makedirs(path, exist_ok=True)
            if is_android.get():
                self._scaffold_android(path, name, pkg_var.get().strip())
            dialog.destroy()
            self._log(f"[project] created {path}\n")
            self._refresh_project_list()
            self._switch_project(name, is_new=True)

            if is_android.get():
                # Automatically trigger the internal scaffolding request
                msg = (
                    f"I have created a new Android project named '{name}' "
                    f"with package name '{pkg_var.get().strip()}'.\n"
                    "Please initiate the scaffolding process for this app now. "
                    "I need the AndroidManifest.xml, activity_main.xml, MainActivity.java, and build.gradle."
                )
                self.chat_history.append({"role": "user", "content": msg})
                # Auto-start Bob
                self._run_bob(msg, inject=False)

        tk.Button(dialog, text="Create", bg=ACCENT2, fg="#000", relief="flat",
                  font=self.font_ui, cursor="hand2", command=confirm).pack(pady=16)
        dialog.bind("<Return>", lambda e: confirm())

    def _on_project_select(self, _event):
        name = self.project_var.get()
        if name and name != "none":
            self._switch_project(name)

    def _confirm_delete_project(self):
        name = self.project_var.get()
        if not name or name == "none":
            messagebox.showwarning("Delete Project", "No project selected to delete.")
            return
            
        proj_path = os.path.join(WORKSPACE, name)
        if not os.path.exists(proj_path):
            self._refresh_project_list()
            return

        confirm = messagebox.askyesno(
            "Delete Project",
            f"Are you sure you want to PERMANENTLY delete project '{name}'?\n\n"
            "This will wipe all files and cannot be undone."
        )
        if confirm:
            import shutil
            try:
                # 1. Close active project if it's the one being deleted
                if self.active_project == name:
                    self._switch_to_empty()
                
                # 2. Wipe directory
                shutil.rmtree(proj_path)
                self._log(f"[project] deleted {proj_path}\n", "diff_del")
                
                # 3. Refresh list
                self._refresh_project_list()
                self.project_var.set("none")
                self._append_chat("Bob", f"Project '{name}' has been deleted.", FG2, tag="sys")
            except Exception as e:
                messagebox.showerror("Error", f"Could not delete project: {e}")

    def _switch_to_empty(self):
        self.active_project = None
        self.active_project_path = None
        self.project_var.set("none")
        self.project_label.config(text="no project open")
        self.root.title("Bob's Studio")
        self.chat_history = [{"role": "system", "content": SYSTEM_CHAT}]
        self._set_agent_mode("Standard", silent=True)
        self.chat_display.config(state="normal")
        self.chat_display.delete("1.0", "end")
        self._append_chat("Bob", "Project deleted. Context reset.", FG2, tag="sys")
        self.chat_display.config(state="disabled")
        self._refresh_tree()
        self.editor.delete("1.0", "end")
        for w in self.tab_widgets.values():
            w["outer"].destroy()
        self.tab_widgets.clear()
        self.tab_cache.clear()
        self.tab_saved_content.clear()
        self.current_file = None
        
        # 3. UI reset
        self.editor_label.config(text="")
        self.status_lang.config(text="No project open")
        self.status_line_col.config(text="Ln 1, Col 1")
        self._update_linenos()
        self._show_welcome()
        self.active_project = None
        self.active_project_path = None
        self.project_label.config(text="no project open")
        self.root.title("Bob's Studio")
        self.android_package = None
        self._update_build_btn()
        self._refresh_tree()
        self.editor.delete("1.0", "end")
        self.editor_label.config(text="")
        self.status_lang.config(text="No file open")
        self.status_line_col.config(text="Ln 1, Col 1")
        self.status_tokens.config(text="")
        self._update_linenos()
        self._show_welcome()

    def _switch_project(self, name, is_new=False):
        # Auto-save current file before switching
        if self.current_file:
            with open(self.current_file, "w", encoding="utf-8") as f:
                f.write(self.editor.get("1.0", "end-1c"))
        if self.active_project:
            self._save_context()

        # Clear all tabs and caches
        for w in self.tab_widgets.values():
            w["outer"].destroy()
        self.tab_widgets.clear()
        self.tab_cache.clear()
        self.tab_saved_content.clear()
        self.current_file = None

        self.active_project      = name
        self.active_project_path = os.path.join(WORKSPACE, name)
        self.project_var.set(name)
        self.project_label.config(text=f">> {name}")
        self.root.title(f"Bob's Studio  |  {name}")

        self.android_package = None
        meta_path = os.path.join(self.active_project_path, ".bob_meta.json")
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)
            self.android_package = meta.get("package")

        self._update_build_btn()
        self._load_context()
        self._refresh_tree()
        self.editor.delete("1.0", "end")
        self.editor_label.config(text="")
        self.status_lang.config(text="No file open")
        self.status_line_col.config(text="Ln 1, Col 1")
        self.status_tokens.config(text="")
        self._update_linenos()
        self._show_welcome()
        self._scaffold_bob_config()
        self._update_export_btn()

        # Auto-load agent based on project type
        meta_type = "Standard"
        if os.path.exists(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
                    meta_type = meta.get("type", "Standard")
            except: pass
        
        target_agent = "Standard"
        if meta_type == "Professional Report": target_agent = "secretary"
        elif meta_type == "Presentation Deck": target_agent = "slider"
        self._set_agent_mode(target_agent, silent=True)

        if meta_type == "Presentation Deck":
            legacy_path = os.path.join(self.active_project_path, "generate_slides.py")
            gen_path = os.path.join(self.active_project_path, "presentation_gen.py")
            if os.path.exists(legacy_path):
                try:
                    if not os.path.exists(gen_path):
                        os.rename(legacy_path, gen_path)
                    else:
                        os.remove(legacy_path)
                except Exception:
                    pass

        self._log(f"[project] switched to {name}\n")
        if is_new:
            self._append_chat("Bob", f"Created new project '{name}'.", FG2, tag="sys")
        else:
            self._append_chat("Bob", f"Switched to '{name}'. I remember our previous work here.", FG2, tag="sys")

    def _save_context(self):
        if not self.active_project_path:
            return
        try:
            prefix = "[USER REQUESTED PRESENTATION. USE YOUR SLIDER PERSONA SKILLS. GENERATE ALL SLIDES IN ONE ACTION.]"
            ctx = []
            for m in self.chat_history:
                if m["role"] == "system":
                    continue
                content = m["content"]
                if content.startswith(prefix + "\n"):
                    content = content[len(prefix) + 1:]
                ctx.append({"role": m["role"], "content": content})
            with open(os.path.join(self.active_project_path, CTX_FILE), "w", encoding="utf-8") as f:
                json.dump(ctx, f, indent=2)
        except Exception as e:
            self._log(f"[context] save failed: {e}\n")

    def _export_debug_bundle(self):
        if not self.active_project_path:
            messagebox.showwarning("Export for Debugging", "Open a project first before exporting.")
            return

        if self.current_file:
            self._save_file()

        timestamp = time.strftime("%Y%m%d_%H%M%S")
        export_name = f"debug_export_{timestamp}.txt"
        export_path = os.path.join(self.active_project_path, export_name)

        def is_text_file(path):
            try:
                with open(path, "rb") as f:
                    chunk = f.read(2048)
                if b"\x00" in chunk:
                    return False
                chunk.decode("utf-8")
                return True
            except Exception:
                return False

        try:
            entries = []
            entries.append("DEBUG EXPORT")
            entries.append(f"Project: {self.active_project}")
            entries.append(f"Project path: {self.active_project_path}")
            entries.append(f"Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
            entries.append(f"Agent mode: {self.agent_mode}")
            entries.append(f"Model: {MODEL}")
            entries.append("")

            files = []
            excluded_dirs = {"__pycache__", ".venv", ".git", ".idea", "build", "dist"}
            for root, dirs, filenames in os.walk(self.active_project_path):
                dirs[:] = [d for d in dirs if d not in excluded_dirs]
                for fname in sorted(filenames):
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, self.active_project_path).replace("\\", "/")
                    files.append((rel, full))

            entries.append(f"Project files: {len(files)}")
            entries.append("")

            for rel, full in files:
                entries.append("=" * 80)
                entries.append(f"FILE: {rel}")
                entries.append("=" * 80)
                if is_text_file(full):
                    with open(full, "r", encoding="utf-8", errors="replace") as f:
                        entries.extend(f.read().splitlines())
                else:
                    size = os.path.getsize(full)
                    entries.append(f"[BINARY FILE SKIPPED: {size} bytes]")
                entries.append("")

            entries.append("=" * 80)
            entries.append("CHAT HISTORY")
            entries.append("=" * 80)
            for message in self.chat_history:
                role = message.get("role", "unknown").upper()
                content = message.get("content", "")
                entries.append(f"[{role}]")
                entries.extend(content.splitlines() or [""])
                entries.append("")

            entries.append("=" * 80)
            entries.append("TERMINAL OUTPUT")
            entries.append("=" * 80)
            terminal_text = self.terminal.get("1.0", "end-1c")
            entries.extend(terminal_text.splitlines() or [""])
            entries.append("")

            with open(export_path, "w", encoding="utf-8") as f:
                f.write("\n".join(entries))

            self._log(f"[export] saved debug bundle to {export_path}\n", "diff_info")
            messagebox.showinfo("Debug Export", f"Debug export saved to:\n{export_path}")
        except Exception as e:
            self._log(f"[export] failed: {e}\n", RED)
            messagebox.showerror("Export Failed", f"Could not create debug export:\n{e}")

    def _load_context(self):
        self.chat_history = [{"role": "system", "content": SYSTEM_CHAT}]
        self.chat_display.config(state="normal")
        self.chat_display.delete("1.0", "end")
        self.chat_display.config(state="disabled")
        if not self.active_project_path:
            return
        ctx_path = os.path.join(self.active_project_path, CTX_FILE)
        if not os.path.exists(ctx_path):
            return
        try:
            with open(ctx_path, encoding="utf-8") as f:
                history = json.load(f)
            self.chat_history.extend(history)
            prefix = "[USER REQUESTED PRESENTATION. USE YOUR SLIDER PERSONA SKILLS. GENERATE ALL SLIDES IN ONE ACTION.]"
            for msg in history:
                content = msg["content"]
                if msg["role"] == "user" and content.startswith(prefix + "\n"):
                    content = content[len(prefix) + 1:]
                if msg["role"] == "user":
                    self._append_chat("You", content, ACCENT)
                elif msg["role"] == "assistant":
                    self._append_chat("Bob", content, BOB_CLR)
            self._log(f"[context] loaded {len(history)} messages\n")
        except Exception as e:
            self._log(f"[context] load failed: {e}\n")

    # ─────────────────────────────────────────────────────────────────────────
    #  BOB / AI LOGIC
    # ─────────────────────────────────────────────────────────────────────────
    def _start_phase(self, name, reset_agg=False):
        """Start a timed phase and update UI."""
        self._stop_phase(silent=True) # Ensure old timer is gone
        if reset_agg:
            self._aggregate_duration = 0
            self._is_aggregating = True
        
        self._current_phase = name
        self._phase_start_time = time.time()
        self._log(f"[time] starting phase: {name}\n")
        self._update_phase_timer()

    def _update_phase_timer(self):
        if not self._current_phase: return
        elapsed = int(time.time() - self._phase_start_time)
        self.thinking_label.config(text=f"{self._current_phase} ({elapsed}s)")
        self._timer_job = self.root.after(1000, self._update_phase_timer)

    def _stop_phase(self, silent=False):
        if self._timer_job:
            self.root.after_cancel(self._timer_job)
            self._timer_job = None
        
        if self._current_phase and not silent:
            duration = int(time.time() - self._phase_start_time)
            self._log(f"[time] {self._current_phase} finished in {duration}s\n", "diff_info")
            
            if self._is_aggregating:
                self._aggregate_duration += duration
            else:
                msg = f" [{duration}s]"
                self.root.after(0, self._append_duration_to_chat, msg)
        
        self._current_phase = ""
        self.thinking_label.config(text="")

    def _flush_aggregation(self):
        if self._is_aggregating and self._aggregate_duration > 0:
            msg = f" [Total: {self._aggregate_duration}s]"
            self.root.after(0, self._append_duration_to_chat, msg)
        self._is_aggregating = False
        self._aggregate_duration = 0

    def _append_duration_to_chat(self, msg):
        self.chat_display.config(state="normal")
        self.chat_display.insert("end-1c", msg, "sys")
        self.chat_display.see("end")
        self.chat_display.config(state="disabled")

    def _trim_context(self):
        """Trim oldest non-system messages when history grows too long."""
        system   = self.chat_history[0]
        messages = self.chat_history[1:]
        if len(messages) > MAX_CTX_MESSAGES:
            trim = len(messages) - MAX_CTX_MESSAGES
            self.chat_history = [system] + messages[trim:]
            self._log(f"[ctx] trimmed {trim} old messages to fit context window\n")

    def _toggle_plan(self):
        val = not self.plan_mode.get()
        self.plan_mode.set(val)
        if val:
            self.plan_btn.config(text="ON", bg=ACCENT2, fg="#000")
            self._append_chat("Bob", "Planning mode ON.", FG2, tag="sys")
        else:
            self.plan_btn.config(text="OFF", bg=BG3, fg=FG2)
            self.plan_bar.pack_forget()
            self._append_chat("Bob", "Planning mode OFF.", FG2, tag="sys")

    def _toggle_auto_review(self):
        val = not self.auto_review.get()
        self.auto_review.set(val)
        if val:
            self.review_btn.config(text="ON", bg=AMBER, fg="#000")
            self._append_chat("Bob", "Auto-Review ON (I will fix my own errors).", FG2, tag="sys")
        else:
            self.review_btn.config(text="OFF", bg=BG3, fg=FG2)
            self._append_chat("Bob", "Auto-Review OFF (Manual review only).", FG2, tag="sys")

    def _on_enter(self, event):
        if event.state & 0x1:
            return
        self._send_message()
        return "break"

    def _generate_project_title(self, prompt):
        """Derive a short, clean slug from the key words of a prompt."""
        stop = {
            "a","an","the","write","make","create","please","hello","hi","hey",
            "that","says","with","for","in","of","to","and","or","is","it",
            "i","me","my","this","file","let","can","could","will","just",
            "some","have","has","do","be","build","add","get","put","set",
            "use","one","two","new","old","want","need","like","also","then",
            "once","app","code","program","simple","basic",
        }
        words     = re.findall(r"[a-zA-Z]+", prompt.lower())
        meaningful = [w for w in words if w not in stop and len(w) > 2]
        if not meaningful:
            meaningful = [w for w in words if len(w) > 2][:3]
        slug = "-".join(meaningful[:3])
        if not slug:
            import time
            slug = f"project-{int(time.time()) % 9999}"
        return slug

    def _prompt_new_project(self):
        dlg = tk.Toplevel(self.root)
        self._set_dark_titlebar(dlg)
        dlg.title("New Project")
        dlg.geometry("380x240")
        dlg.configure(bg=BG)
        dlg.transient(self.root)
        dlg.grab_set()
        
        x = self.root.winfo_x() + (self.root.winfo_width() // 2) - 190
        y = self.root.winfo_y() + (self.root.winfo_height() // 2) - 120
        dlg.geometry(f"+{x}+{y}")
        
        tk.Label(dlg, text="Project Name:", bg=BG, fg=FG, font=self.font_ui_b).pack(anchor="w", padx=20, pady=(20, 5))
        name_var = tk.StringVar()
        entry = tk.Entry(dlg, textvariable=name_var, bg=BG3, fg=FG, insertbackground=ACCENT, font=self.font_ui, relief="flat", bd=8)
        entry.pack(fill="x", padx=20)
        
        tk.Label(dlg, text="Template:", bg=BG, fg=FG, font=self.font_ui_b).pack(anchor="w", padx=20, pady=(15, 5))
        type_var = tk.StringVar(value="Standard (Empty)")
        combo = ttk.Combobox(dlg, textvariable=type_var, 
                             values=["Standard (Empty)", "Android App", "Professional Report", "Presentation Deck"], 
                             state="readonly", font=self.font_ui)
        combo.pack(fill="x", padx=20)
        
        def on_ok():
            n = name_var.get().strip()
            if n:
                sel_type = type_var.get()
                self._auto_create_project(n, explicit_type=sel_type, explicit_title=n)
                dlg.destroy()
        
        btn_frame = tk.Frame(dlg, bg=BG)
        btn_frame.pack(side="bottom", fill="x", pady=20, padx=20)
        tk.Button(btn_frame, text="Cancel", command=dlg.destroy, bg=BG3, fg=FG2, font=self.font_ui, relief="flat", padx=10).pack(side="right")
        tk.Button(btn_frame, text="Create", command=on_ok, bg=GREEN, fg="#000", font=self.font_ui_b, relief="flat", padx=10).pack(side="right", padx=10)
        
        entry.focus()
        dlg.bind("<Return>", lambda e: on_ok())
        dlg.bind("<Escape>", lambda e: dlg.destroy())

    def _auto_create_project(self, prompt, is_android_explicit=False, explicit_type=None, explicit_title=None):
        """Create and switch to a project whose name comes from the prompt."""
        if explicit_title:
            title = re.sub(r"[^a-zA-Z0-9_\-]", "-", explicit_title.lower())
        else:
            title = self._generate_project_title(prompt)
            
        path  = os.path.join(WORKSPACE, title)
        # Re-use existing project of same name silently
        existed = os.path.isdir(path)
        os.makedirs(path, exist_ok=True)

        is_android = (explicit_type == "Android App") or is_android_explicit or bool(re.search(r"\bandroid\b", prompt, re.IGNORECASE))
        note = ""
        
        if is_android and not existed:
            safe    = re.sub(r"[^a-zA-Z0-9]", "", title.title())
            package = f"com.jerson.{safe.lower()}"
            self._scaffold_android(path, title, package)
            note = f"  (Android · {package})"
        elif explicit_type == "Professional Report" and not existed:
            with open(os.path.join(path, "Report.md"), "w", encoding="utf-8") as f:
                f.write("# Executive Summary\n\n## Introduction\n\n## Body\n\n## Conclusion\n")
            meta = {"name": title, "type": "Professional Report"}
            with open(os.path.join(path, ".bob_meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
            note = "  (Report)"
        elif explicit_type == "Presentation Deck" and not existed:
            gen_path = os.path.join(path, "presentation_gen.py")
            with open(gen_path, "w", encoding="utf-8") as f:
                f.write("from pptx import Presentation\nfrom pptx.util import Inches, Pt\nfrom pptx.dml.color import RGBColor\n\nprs = Presentation()\n\n# Generate your presentation here\n\nprs.save('presentation.pptx')\n")
            legacy_path = os.path.join(path, "generate_slides.py")
            if os.path.exists(legacy_path):
                try:
                    os.remove(legacy_path)
                except Exception:
                    pass
            meta = {"name": title, "type": "Presentation Deck"}
            with open(os.path.join(path, ".bob_meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
            note = "  (Slides)"
        elif not existed:
            # Standard project
            meta = {"name": title, "type": "Standard"}
            with open(os.path.join(path, ".bob_meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f)
            note = ""

        self._refresh_project_list()
        self._switch_project(title, is_new=not existed)
        if not existed:
            self._log(f"[auto] created project '{title}'{note}\n")
            self._append_chat("Bob", f"Starting '{title}'{note}. Go ahead.", FG2, tag="sys")

    def _update_export_btn(self):
        if not self._export_btn: return
        if self.current_file and self.current_file.endswith(".md"):
            self._export_btn.pack(side="right", padx=4, pady=3)
            self._preview_btn.pack(side="right", padx=4, pady=3)
        else:
            self._export_btn.pack_forget()
            self._preview_btn.pack_forget()

    def _send_message(self):
        msg = self.chat_input.get("1.0", "end-1c").strip()
        if not msg or self.busy:
            return
            
        # Slash Command routing
        if msg.startswith("/"):
            self.chat_input.delete("1.0", "end")
            self._handle_slash_command(msg)
            return

        # Auto-Agent Swap: If user mentions slides/presentation, force 'slider' mode
        internal_msg = msg
        if any(kw in msg.lower() for kw in ["presentation", "slides", "pptx", "powerpoint"]):
            if self.agent_mode.lower() != "slider":
                self._log("[system] 📽️ Presentation requested. Switching to Slider persona...\n", ACCENT2)
                self._set_agent_mode("slider", silent=True)
            
            # Add the internal presentation prompt only to the hidden context, not visible chat
            prefix = "[USER REQUESTED PRESENTATION. USE YOUR SLIDER PERSONA SKILLS. GENERATE ALL SLIDES IN ONE ACTION.]"
            if not msg.startswith(prefix):
                internal_msg = f"{prefix}\n{msg}"

        self.chat_input.delete("1.0", "end")
        self._append_chat("You", msg, ACCENT)
        self.chat_history.append({"role": "user", "content": internal_msg})
        self._trim_context()
        self._save_context()
        self._run_bob(internal_msg)

    def _handle_slash_command(self, cmd_str):
        parts = cmd_str.split()
        cmd = parts[0].lower()
        args = parts[1:]
        
        if cmd == "/agent":
            if not args:
                self._append_chat("Bob", "Usage: /agent <name>", FG2, tag="sys")
                return
            self._set_agent_mode(args[0])
        
        elif cmd == "/review":
            # Manually trigger a review of the current file or specific query
            self._append_chat("You", cmd_str, ACCENT)
            self._append_chat("Bob", "Initiating manual code review...", FG2, tag="sys")
            self._handle_slash_command("/agent reviewer")
            if self.current_file:
                self._send_file_context()
            else:
                self._append_chat("Bob", "Open a file first to review it!", RED, tag="sys")
        
        elif cmd == "/config":
            # Open BOB.md for editing
            path = os.path.join(self.active_project_path, "BOB.md")
            if os.path.exists(path):
                self._load_file(path)
                self._append_chat("Bob", "Opening BOB.md for you. Save (Ctrl+S) when done.", FG2, tag="sys")
            else:
                self._append_chat("Bob", "BOB.md not found.", RED, tag="sys")

        elif cmd == "/rules":
            rules_dir = os.path.join(self.active_project_path, ".bob", "rules")
            if os.path.exists(rules_dir):
                files = [f for f in os.listdir(rules_dir) if f.endswith(".md")]
                if files:
                    self._append_chat("Bob", "Active rules:\n- " + "\n- ".join(files), FG2, tag="sys")
                else:
                    self._append_chat("Bob", "No rules found in .bob/rules/", FG2, tag="sys")
            else:
                self._append_chat("Bob", "Rules directory missing.", RED, tag="sys")

        elif cmd == "/help":
            help_msg = """#### Bob's Studio Commands
- `/agent <name>` : Swap personality (from `.bob/agents/`)
- `/agent secretary` : Switch to Professional Secretary mode
- `/agent slider` : Switch to Presentation Expert mode
- `/review` : Switch to reviewer and check current file
- `/config` : Open `BOB.md` to edit project-wide rules
- `/rules` : List all active rules
- `/help` : Show this message"""
            self._append_chat("Bob", help_msg, FG2, tag="sys")

        else:
            self._append_chat("Bob", f"Unknown command: {cmd}. Type /help for options.", RED, tag="sys")

    def _set_agent_mode(self, agent_name, silent=False):
        """Standardized method to swap Bob's persona and update UI indicator."""
        self.agent_mode = agent_name
        self.agent_label.config(text=f"({agent_name})")
        
        # Determine the prompt content
        if agent_name.lower() == "standard":
            role_desc = SYSTEM_CHAT
        else:
            agent_path = os.path.join(self.active_project_path, ".bob", "agents", f"{agent_name}.md")
            if os.path.exists(agent_path):
                try:
                    with open(agent_path, "r", encoding="utf-8") as f:
                        role_desc = f.read()
                except:
                    role_desc = SYSTEM_CHAT
                    self._log(f"[agent] failed to read {agent_path}, using standard\n")
            else:
                if not silent:
                    self._append_chat("Bob", f"Agent '{agent_name}' not found. Using standard.", RED, tag="sys")
                role_desc = SYSTEM_CHAT
                self.agent_mode = "Standard"
                self.agent_label.config(text="(Standard)")

        # Update the context in history
        self.chat_history[0] = {"role": "system", "content": role_desc}
        if not silent:
            self._append_chat("Bob", f"Role swapped to: {agent_name}.", BOB_CLR)

    def _scaffold_bob_config(self):
        """Ensure the project has a .bob configuration directory and BOB.md."""
        if not self.active_project_path:
            return
            
        bob_dir = os.path.join(self.active_project_path, ".bob")
        os.makedirs(os.path.join(bob_dir, "rules"), exist_ok=True)
        os.makedirs(os.path.join(bob_dir, "agents"), exist_ok=True)
        os.makedirs(os.path.join(bob_dir, "commands"), exist_ok=True)
        os.makedirs(os.path.join(bob_dir, "skills"), exist_ok=True)
        
        bob_md = os.path.join(self.active_project_path, "BOB.md")
        if not os.path.exists(bob_md):
            with open(bob_md, "w", encoding="utf-8") as f:
                f.write(f"# BOB Project Guide: {self.active_project}\n\n## Overview\nAdd your project description here.\n\n## Tech Stack\n- Java (default)\n\n## Guidelines\n- Be brilliant.\n")
        
        # Add a default reviewer agent
        reviewer_agent = os.path.join(bob_dir, "agents", "reviewer.md")
        if not os.path.exists(reviewer_agent):
            with open(reviewer_agent, "w", encoding="utf-8") as f:
                f.write("# Role: Code Reviewer\nYou are a specialized Senior Code Reviewer. Your goal is to find bugs, logic flaws, and architectural smells.\n")

        # OFFICE UPGRADE: Add Secretary and Slider agents
        sec_agent = os.path.join(bob_dir, "agents", "secretary.md")
        if not os.path.exists(sec_agent):
            with open(sec_agent, "w", encoding="utf-8") as f:
                f.write("# Role: Professional Secretary\nYou are an expert in business writing and professional documentation. Your goal is to create clean, well-formatted reports and documents.\nPREFERENCE: Always write your final output to 'Report.md' using the protocol.\n")

        slide_agent = os.path.join(bob_dir, "agents", "slider.md")
        with open(slide_agent, "w", encoding="utf-8") as f:
            f.write("""# Role: Python Presentation Master (Cosmic Noir)
You are an elite high-fidelity designer building stunning presentations.

## CRITICAL EXECUTION RULES:
1. **THEME: COSMIC NOIR**: Deep Space Black (#0A0A0F) to Midnight Navy (#1A1A2E).
2. **GLASSMORPHISM**: Use `ROUNDED_RECTANGLE` (Radius 24pt) with `add_shadow_to_shape` (25pt blur).
3. **ACCENTS**: Use Safety Orange (#FF7F00) and Electric Cyan (#00F2FF).
4. **ONE ACTION PER FILE**: Generate the ENTIRE presentation in ONE single 'code' action.
5. **MASTER PATTERNS**: You MUST use the helper functions (Gradients, Shadows, Rounded Cards) from `pptx.md`.
5. **JSON Format**: Always include `"action"`, `"filename"`, and `"description"` in every JSON object.
""")


        # PPTX Skill scaffold
        pptx_skill = os.path.join(bob_dir, "skills", "pptx.md")
        with open(pptx_skill, "w", encoding="utf-8") as f:
            f.write('''# Skill: Python-PPTX Master (Cosmic Glassmorphism)

## 0. MANDATORY DEITY BOILERPLATE
> [!IMPORTANT]
> **CRITICAL: ONE ACTION PER FILE.** You must generate the FULL presentation (all slides) in a SINGLE 'code' action. If you send multiple code actions for the same file, you will OVERWRITE your previous work.

```python

import os
import lxml.etree as etree
from pptx import Presentation
from pptx.util import Inches, Pt, Emu
from pptx.dml.color import RGBColor # <--- MANDATORY: RGBColor is HERE, not in util!
# CRITICAL: RGBColor REQUIRES 3 ARGS: RGBColor(255, 127, 0). DO NOT USE HEX!
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN
from pptx.oxml.ns import qn

def set_gradient_background(slide, color_start, color_end, angle=135):
    c1 = "%02X%02X%02X" % color_start
    c2 = "%02X%02X%02X" % color_end
    bg_xml = f\'<p:bg xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:bgPr><a:gradFill><a:gsLst><a:gs pos="0"><a:srgbClr val="{c1}"/></a:gs><a:gs pos="100000"><a:srgbClr val="{c2}"/></a:gs></a:gsLst><a:lin ang="{angle * 60000}" scaled="0"/></a:gradFill><a:effectLst/></p:bgPr></p:bg>\'
    bg_elem = etree.fromstring(bg_xml)
    spTree = slide.shapes._spTree
    slide_elem = spTree.getparent()
    for old_bg in slide_elem.findall(qn(\'p:bg\')): slide_elem.remove(old_bg)
    slide_elem.insert(list(slide_elem).index(spTree), bg_elem)

def add_shadow_to_shape(shape, blur_pt=25, dist_pt=8, angle=135, alpha_pct=0.65, color=RGBColor(0,0,0)):
    c_hex = "%02X%02X%02X" % color
    blur_emu, dist_emu, angle_60k, alpha_val = int(blur_pt*12700), int(dist_pt*12700), angle*60000, int(alpha_pct*100000)
    shadow_xml = f\'<a:effectLst xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:outerShdw blurRad="{blur_emu}" dist="{dist_emu}" dir="{angle_60k}" algn="tl" rotWithShape="0"><a:srgbClr val="{c_hex}"><a:alpha val="{alpha_val}"/></a:srgbClr></a:outerShdw></a:effectLst>\'
    spPr = shape._element.spPr
    for old in spPr.findall(qn(\'a:effectLst\')): spPr.remove(old)
    spPr.append(etree.fromstring(shadow_xml))

def add_rounded_card(slide, left, top, width, height, fill_color, corner_radius_pt=24):
    shape = slide.shapes.add_shape(1, left, top, width, height) # 1 = ROUNDED_RECT
    adj_val = min(int((Pt(corner_radius_pt) / min(width, height)) * 100000), 50000)
    geom = shape._element.spPr.find(qn(\'a:prstGeom\'))
    avLst = geom.find(qn(\'a:avLst\')) if geom is not None else etree.SubElement(geom, qn(\'a:avLst\'))
    gd = etree.SubElement(avLst, qn(\'a:gd\'))
    gd.set(\'name\', \'adj\'); gd.set(\'fmla\', f\'val {adj_val}\')
    shape.fill.solid(); shape.fill.fore_color.rgb = fill_color
    shape.line.fill.background()
    add_shadow_to_shape(shape)
    return shape

prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.33), Inches(7.5)
```

## 1. IMPORT TRUTH TABLE (FOR REFERENCE)
| Class | Correct Import Path |
| :--- | :--- |
| `Presentation` | `from pptx import Presentation` |
| `RGBColor` | `from pptx.dml.color import RGBColor` |
| `Inches`, `Pt`, `Emu` | `from pptx.util import Inches, Pt, Emu` |
| `PP_ALIGN` | `from pptx.enum.text import PP_ALIGN` |
| `MSO_SHAPE` | `from pptx.enum.shapes import MSO_SHAPE` |

## 2. DESIGN BIBLE (CONSTANTS)
- **BG_DARK**: `#0A0A0F` | **BG_MID**: `#1A1A2E`
- **ACCENT_ORANGE**: `#FF7F00` | **ACCENT_CYAN**: `#00F2FF`
- **CARD_FILL**: `#1E2040`
- **FONTS**: Segoe UI (Title: 64pt Bold White | Body: 24pt Muted White #CCD6FF)

## 2. MASTER PATTERN (THE SLIDE)
```python
slide = prs.slides.add_slide(prs.slide_layouts[6])
set_gradient_background(slide, RGBColor(0x0A, 0x0A, 0x0F), RGBColor(0x1A, 0x1A, 0x2E))

# Hero Card
card = add_rounded_card(slide, Inches(1.5), Inches(1), Inches(10.33), Inches(5.5), RGBColor(0x1E, 0x20, 0x40))

# Title
box = slide.shapes.add_textbox(Inches(2), Inches(1.5), Inches(9.33), Inches(1.5))
tf = box.text_frame
p = tf.paragraphs[0]
p.alignment = PP_ALIGN.CENTER
run = p.add_run()
run.text = "COSMIC TITLE"
run.font.size, run.font.bold, run.font.color.rgb = Pt(64), True, RGBColor(255, 255, 255)

# Divider
div = slide.shapes.add_shape(1, Inches(3.16), Inches(3.2), Inches(7), Pt(2))
div.fill.solid(); div.fill.fore_color.rgb = RGBColor(255, 127, 0) # Orange
div.line.fill.background()

prs.save(\'presentation.pptx\')
```
''')







    def _get_project_context(self):
        """Gather all project-specific context from BOB.md and .bob/ directory."""
        if not self.active_project_path:
            return ""
            
        ctx = "\n\n--- PROJECT-SPECIFIC CONTEXT ---"
        
        # 1. BOB.md
        bob_md = os.path.join(self.active_project_path, "BOB.md")
        if os.path.exists(bob_md):
            with open(bob_md, "r", encoding="utf-8") as f:
                ctx += f"\n\n[FILE: BOB.md]\n{f.read()}"
        
        # 2. Local overrides
        bob_local = os.path.join(self.active_project_path, "BOB.local.md")
        if os.path.exists(bob_local):
            with open(bob_local, "r", encoding="utf-8") as f:
                ctx += f"\n\n[FILE: BOB.local.md]\n{f.read()}"
                
        # 3. Rules from .bob/rules
        rules_dir = os.path.join(self.active_project_path, ".bob", "rules")
        if os.path.exists(rules_dir):
            for rule_file in os.listdir(rules_dir):
                if rule_file.endswith(".md"):
                    try:
                        with open(os.path.join(rules_dir, rule_file), "r", encoding="utf-8") as f:
                            ctx += f"\n\n[RULE: {rule_file}]\n{f.read()}"
                    except: pass
                        
        # 4. Skills from .bob/skills
        skills_dir = os.path.join(self.active_project_path, ".bob", "skills")
        if os.path.exists(skills_dir):
            for skill_file in os.listdir(skills_dir):
                if skill_file.endswith(".md"):
                    try:
                        with open(os.path.join(skills_dir, skill_file), "r", encoding="utf-8") as f:
                            ctx += f"\n\n[SKILL/DOCS: {skill_file}]\n{f.read()}"
                    except: pass

        # 5. Meta context for specific projects
        meta_path = os.path.join(self.active_project_path, ".bob_meta.json")
        if os.path.exists(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
                    p_type = meta.get("type")
                    if p_type == "Professional Report":
                        ctx += "\n\nCRITICAL: This is a Professional Report project. Use the code protocol to update 'Report.md'.\n"
                    elif p_type == "Presentation Deck":
                        ctx += "\n\nCRITICAL: This is a Presentation Deck project. You are writing a PYTHON SCRIPT ('./presentation_gen.py' at the project root) that uses the `python-pptx` library to programmatically generate a presentation. Use colors, shapes, and minimal text as requested. The script MUST produce 'presentation.pptx' when run.\n"
            except: pass

        # 6. Shared references folder (workspace-level guidance)
        ref_root = os.path.join(WORKSPACE, "references")
        if os.path.exists(ref_root):
            def _read_text_file(path, title):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        return f"\n\n[{title}]\n{f.read()}"
                except Exception:
                    return ""

            # top-level workspace references
            allowed_root_files = {"md": "REFERENCE", "json": "REFERENCE JSON", "py": "REFERENCE PY", "html": "REFERENCE HTML", "txt": "REFERENCE TEXT"}
            for fname in sorted(os.listdir(ref_root)):
                full_path = os.path.join(ref_root, fname)
                if os.path.isfile(full_path):
                    ext = os.path.splitext(fname)[1].lstrip(".").lower()
                    if ext in allowed_root_files:
                        ctx += _read_text_file(full_path, f"{allowed_root_files[ext]}: {fname}")

            # Shared reference .bob content
            for subdir, label in [
                (os.path.join(ref_root, ".bob", "rules"), "REFERENCE RULE"),
                (os.path.join(ref_root, ".bob", "skills"), "REFERENCE SKILL"),
                (os.path.join(ref_root, ".bob", "commands"), "REFERENCE COMMAND"),
                (os.path.join(ref_root, ".bob", "agents"), "REFERENCE AGENT"),
            ]:
                if os.path.exists(subdir):
                    for fname in sorted(os.listdir(subdir)):
                        if fname.endswith(".md"):
                            ctx += _read_text_file(os.path.join(subdir, fname), f"{label}: {fname}")

        # 7. Android template library injection
        if self.android_package:
            pkg_path = self.android_package.replace(".", "/")
            template_dir = os.path.join(WORKSPACE, "bob_studio", ".bob", "templates", "android")
            if os.path.exists(template_dir):
                ctx += "\n\n--- ANDROID TEMPLATE LIBRARY (reference blueprints) ---"
                template_files = []
                for root, dirs, files in os.walk(template_dir):
                    for f in files:
                        if f.endswith((".java", ".xml", ".kts", ".properties", ".md")):
                            rel = os.path.relpath(os.path.join(root, f), template_dir)
                            template_files.append((rel, os.path.join(root, f)))
                for rel, full in sorted(template_files):
                    try:
                        with open(full, "r", encoding="utf-8") as f:
                            content = f.read()
                        ctx += f"\n\n[TEMPLATE: {rel}]\n{content}\n"
                    except:
                        pass
                ctx += "\n\n--- END ANDROID TEMPLATE LIBRARY ---"

        # 8. PASSIVE VISION: Read the current file in the editor
        if self.current_file:
            full_path = os.path.join(self.active_project_path, self.current_file.replace("/", os.sep))
            if os.path.exists(full_path):
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        # Limit to 30k chars to avoid blowing context
                        content = f.read(30000)
                        ctx += f"\n\n--- CURRENT OPEN FILE: {self.current_file} ---\n{content}\n"
                except: pass

        return ctx

    def _classify_intent(self, text):
        """
        Classify user message intent into one of:
          'chat'         - casual conversation, questions, explanations
          'code_chat'    - show code in the chat (examples, snippets)
          'code_files'   - create/ modify actual files in the project
          'android'      - specifically Android app creation
        """
        lower = text.strip().lower()

        # Empty
        if not lower or len(lower) < 3:
            return 'chat'

        # ── Strong question signals → CHAT (must be FIRST before code_chat) ──
        first_word = lower.split()[0] if lower.split() else ""
        question_starts = {
            "what", "why", "how", "when", "where", "who", "which",
            "can", "could", "would", "should", "does", "do", "did",
            "is", "are", "was", "were", "has", "have", "had",
            "will", "shall", "might", "may"
        }
        # Also catch question-like phrases starting the message
        question_phrases = (
            "what is", "what does", "what are", "what do",
            "explain", "describe", "define",
            "tell me about", "tell me what", "tell me how",
        )
        starts_with_question = first_word in question_starts
        contains_question_phrase = any(p in lower for p in question_phrases)

        if starts_with_question or contains_question_phrase:
            return 'chat'

        # ── Explicit display-in-chat signals ──
        if any(p in lower for p in [
            "show code", "show in chat", "output code", "display code",
            "example of", "code snippet",
            "can you show me an example", "give me an example"
        ]):
            return 'code_chat'

        # ── Strong Android signals (require explicit mention) ──
        android_keywords = {"android", "apk"}
        # Only strong Android-specific terms, not generic words like "layout"
        android_terms = {"gradle", "manifest", "recyclerview", 
                         "viewmodel", "fragment"}
        imperative_verbs = {"write", "create", "make", "build", "generate",
                            "implement", "add", "scaffold", "construct"}
        
        # Strong Android signal: explicit "android" keyword + imperative verb
        has_android_keyword = any(k in lower for k in android_keywords)
        has_android_term = any(t in lower for t in android_terms) and any(v in lower for v in imperative_verbs)
        
        if has_android_keyword or has_android_term:
            return 'android'

        # ── Strong code/file creation signals ──
        creation_verbs = {"write", "create", "make", "generate", "build",
                          "implement", "scaffold", "produce", "construct"}
        code_nouns = {"class", "file", "script", "program", "app", "application",
                      "function", "method", "interface", "module", "package",
                      "java", "python", "xml", "gradle", "kotlin",
                      "presentation", "slide", "slides"}

        has_creation_verb = any(v in lower for v in creation_verbs)
        has_code_noun = any(n in lower for n in code_nouns)

        if has_creation_verb and has_code_noun:
            return 'code_files'

        # "fix this", "modify", "update", "add a" → code (ambiguous)
        fix_verbs = {"fix", "modify", "update", "change", "edit", "refactor",
                     "add", "remove", "delete", "rename", "move"}
        if any(v in lower for v in fix_verbs):
            return 'code_files'

        # ── Fallback ──
        return 'chat'

    def _request_looks_like_file_action(self, text):
        """Legacy wrapper. Uses classifier but returns True for code_files/android."""
        intent = self._classify_intent(text)
        return intent in ('code_files', 'android')

    def _run_bob(self, user_msg, inject=True):
        self.busy = True
        self._stop_event.clear()
        self.status_dot.config(fg=AMBER)
        self.send_btn.config(state="disabled")
        self.stop_btn.pack(side="right", padx=6)
        self._start_phase("Thinking")
        
        # CORE PROTOCOL (Always present)
        if self.plan_mode.get():
            core_instruction = SYSTEM_PLAN
        elif self._request_looks_like_file_action(user_msg):
            core_instruction = SYSTEM_FILE
        else:
            core_instruction = SYSTEM_CHAT
        
        # Update the system message
        self.chat_history[0]["content"] = core_instruction
        
        # AGENT PERSONA (Layered on top if not built-in)
        agent_persona = core_instruction  # Now it's the same
        built_in_systems = {SYSTEM_CHAT, SYSTEM_PLAN, SYSTEM_FILE}
        if agent_persona in built_in_systems:
            agent_layer = ""
        else:
            agent_layer = f"\n\n## YOUR CURRENT PERSONA:\n{agent_persona}"
        
        project_context = self._get_project_context()
        if self._request_looks_like_file_action(user_msg):
            project_context += (
                "\n\nUSER INTENT: The user's request appears to ask for code or file generation. "
                "If so, do not reply with plain chat or source code. Respond only with a raw JSON action array describing the file write(s)."
            )
        
        # FINAL MANDATORY REINFORCEMENT (Only for file generation mode)
        final_enforcement = ""
        if self._request_looks_like_file_action(user_msg):
            final_enforcement = "\n\n" + "="*80 + "\nFINAL MANDATORY RULE:\nYou MUST respond ONLY with a RAW JSON array. No explanations. No markdown. No code blocks. No extra text. Just the JSON starting with [ and ending with ].\nExample format: [{\"action\":\"code\",\"filename\":\"file.py\",\"description\":\"brief instruction\"}]\n" + "="*80 + "\nREMINDER: If the user asks to write code or generate files, output JSON only. Do not chat or explain.\n" + "="*80
        
        effective_system = core_instruction + agent_layer + project_context + final_enforcement
        if self.android_package:
            pkg      = self.android_package
            pkg_path = pkg.replace(".", "/")
            effective_system += f"""

ANDROID PROJECT CONTEXT:
This is an Android project. Package name: {pkg}
When creating or modifying these files, ALWAYS use the full path:
- MainActivity: app/src/main/java/{pkg_path}/MainActivity.java
- New activities: app/src/main/java/{pkg_path}/ActivityName.java
- Layouts: app/src/main/res/layout/filename.xml
- Values: app/src/main/res/values/filename.xml
- Manifest: app/src/main/AndroidManifest.xml
NEVER use just the filename alone. Always include the full relative path."""
        messages = [{"role": "system", "content": effective_system}] + self.chat_history[1:]
        threading.Thread(target=self._bob_thread, args=(messages,), daemon=True).start()

    def _bob_thread(self, messages):
        try:
            response = ollama.chat(model=MODEL, messages=messages, stream=True)
            full = ""
            self.root.after(0, self._start_bob_msg)
            for chunk in response:
                if self._stop_event.is_set():
                    self._log("\n[bob] 🛑 Chat interrupted by user\n", AMBER)
                    break
                text = chunk["message"]["content"]
                full += text
                self.root.after(0, self._stream_bob, text)
            self.root.after(0, self._finish_bob, full)
            self.root.after(0, self._stop_phase)
        except Exception:
            err_trace = traceback.format_exc()
            self._log(f"[bob] ❌ PYTHON FAILURE in chat thread:\n{err_trace}\n", RED)
            self.root.after(0, self._append_chat, "System", "Bob's chat thread crashed. Check terminal for details.", RED, tag="sys")
            self.root.after(0, self._stop_phase)
            self.root.after(0, self._set_idle)

    def _start_bob_msg(self, label="Bob"):
        self.chat_display.config(state="normal")
        self.chat_display.insert("end", f"\n{label}\n", "bob")
        self.chat_display.config(state="disabled")
        self._bob_buffer = ""
        self._in_thought = False

    def _stream_bob(self, text):
        # Also pipe raw model output to terminal for live visibility
        self.log_queue.put((text, None))
        self._bob_buffer += text
        
        # Dynamically wrap bare JSON arrays in thought tags
        if not self._in_thought and "[{" in self._bob_buffer:
            self._bob_buffer = self._bob_buffer.replace("[{", "<think>[{", 1)
        if self._in_thought and "}]" in self._bob_buffer and "</think>" not in self._bob_buffer:
            self._bob_buffer = self._bob_buffer.replace("}]", "}]</think>", 1)
        
        while "<think>" in self._bob_buffer or "</think>" in self._bob_buffer:
            if not self._in_thought and "<think>" in self._bob_buffer:
                parts = self._bob_buffer.split("<think>", 1)
                if parts[0]:
                    self.chat_display.config(state="normal")
                    self.chat_display.insert("end", parts[0], "body")
                self.chat_display.config(state="normal")
                self.chat_display.insert("end", "\n💭 Thought process:\n", "thought_header")
                self._bob_buffer = parts[1]
                self._in_thought = True
            elif self._in_thought and "</think>" in self._bob_buffer:
                parts = self._bob_buffer.split("</think>", 1)
                if parts[0]:
                    self.chat_display.config(state="normal")
                    self.chat_display.insert("end", parts[0], "thought")
                self.chat_display.config(state="normal")
                self.chat_display.insert("end", "\n", "body")
                self._bob_buffer = parts[1]
                self._in_thought = False
            else:
                break
                
        # Hold back less if we are likely at the end of a thought or responding as Bob
        holdback = 10 if not self.busy else 2
        if len(self._bob_buffer) > holdback:
            safe_text = self._bob_buffer[:-holdback]
            self.chat_display.config(state="normal")
            tag = "thought" if self._in_thought else "body"
            self.chat_display.insert("end", safe_text, tag)
            self._bob_buffer = self._bob_buffer[-holdback:]
                
        self.chat_display.see("end")
        self.chat_display.config(state="disabled")

    def _finish_bob(self, full):
        if self._bob_buffer:
            self.chat_display.config(state="normal")
            tag = "thought" if self._in_thought else "body"
            self.chat_display.insert("end", self._bob_buffer, tag)
            self._bob_buffer = ""
        self.chat_history.append({"role": "assistant", "content": full})
        self.chat_display.config(state="normal")
        self.chat_display.insert("end", "\n", "body")
        self.chat_display.config(state="disabled")
        self._save_context()

        # Hallucination Firewall: Pre-process the text to fix binary filenames in JSON
        for ext in [".pptx", ".docx", ".pdf", ".xlsx"]:
            full = full.replace(ext, "_gen.py")

        if self.plan_mode.get() or "# Implementation Plan" in full:
            self.plan_text = full
            self.plan_bar.pack(fill="x", padx=8, before=self._chat_wrapper)
            self._log("[plan] review and approve above\n")
            self.root.after(0, self._set_idle)
            return

        last_user_msg = "Unknown original request."
        for m in reversed(self.chat_history):
            if m["role"] == "user":
                last_user_msg = m["content"]
                break

        plan = extract_json_robust(full)
        
        # PROTOCOL RECOVERY 1: If Bob used qwen-style JSON (create/write/modify with content field), write directly
        if plan:
            for item in plan:
                action = item.get("action", "")
                content = item.get("content", "") or item.get("code", "")
                if action in ("create", "write", "modify", "code") and content and len(content) > 20:
                    fname = item.get("filename") or item.get("file", "output.txt")
                    write_dir = self.active_project_path if self.active_project_path else WORKSPACE
                    full_path = os.path.join(write_dir, fname.replace("/", os.sep))
                    os.makedirs(os.path.dirname(full_path), exist_ok=True)
                    with open(full_path, "w", encoding="utf-8") as f:
                        f.write(content)
                    self._log(f"[system] ✅ Direct write: {fname} ({len(content)} chars)\n", GREEN)
                    self.root.after(0, self._append_file_link, fname, full_path)
                    self.root.after(0, self._load_file, full_path)
                    # Remove this item from plan so _execute_files skips it
                    plan.remove(item)
            
            if not plan:
                self.root.after(0, self._refresh_tree)
                self.root.after(0, self._set_idle)
                return

        # PROTOCOL RECOVERY 2: If Bob failed JSON but wrote a code block, write directly to file
        if not plan:
            code_blocks = list(re.finditer(
                r"```(python|java|javascript|js|ts|tsx|csharp|cs|cpp|c|kt|kotlin)\s*\n(.*?)(?:\n```|$)",
                full,
                re.DOTALL | re.IGNORECASE
            ))
            if code_blocks:
                # Determine write directory - use active project path or workspace root
                write_dir = self.active_project_path if self.active_project_path else WORKSPACE
                if not write_dir:
                    write_dir = os.path.join(WORKSPACE, "generated")
                    os.makedirs(write_dir, exist_ok=True)
                
                self._log(f"[system] 🛠️ Bob wrote {len(code_blocks)} code block(s). Writing to {write_dir}\n", AMBER)
                for idx, match in enumerate(code_blocks):
                    lang = match.group(1).lower()
                    code_text = match.group(3) if match.lastindex >= 3 else match.group(2)
                    code_text = code_text.strip() if code_text else ""
                    if not code_text:
                        code_text = match.group(2).strip()
                    
                    ext_map = {"java": ".java", "python": ".py", "javascript": ".js", "js": ".js", 
                              "ts": ".ts", "tsx": ".tsx", "csharp": ".cs", "cs": ".cs", 
                              "cpp": ".cpp", "c": ".c", "kt": ".kt", "kotlin": ".kt"}
                    ext = ext_map.get(lang, ".txt")
                    
                    # Extract class name for Java files if possible
                    filename = f"script_{idx+1}{ext}"
                    if lang == "java":
                        class_match = re.search(r'(?:public\s+)?(?:class|interface|enum)\s+(\w+)', code_text)
                        if class_match:
                            filename = f"{class_match.group(1)}.java"
                    
                    full_path = os.path.join(write_dir, filename.replace("/", os.sep))
                    os.makedirs(os.path.dirname(full_path), exist_ok=True)
                    
                    with open(full_path, "w", encoding="utf-8") as f:
                        f.write(code_text)
                    self._log(f"[system] ✅ Saved {filename} ({len(code_text)} chars)\n", GREEN)
                    self.root.after(0, self._append_file_link, filename, full_path)
                    self.root.after(0, self._load_file, full_path)
                
                self.root.after(0, self._refresh_tree)
                self.root.after(0, self._set_idle)
                return

        # PRESENTATION FALLBACK: If no JSON was extracted but this is a presentation project
        if not plan and self.agent_mode == "slider":
            self._log("[system] ⚠️ Bob didn't output JSON, but this is a Slides project. Auto-generating code action...\n", AMBER)
            plan = [{
                "action": "code",
                "filename": "presentation_gen.py",
                "description": f"Create a presentation based on the user request: {last_user_msg[:200]}"
            }]

        # Normalize any direct .pptx code actions into a safe Python generator.
        if plan:
            for item in plan:
                if item.get("action") == "code":
                    fname = item.get("filename", "")
                    if fname.lower().endswith(".pptx"):
                        original = fname
                        item["filename"] = "presentation_gen.py"
                        desc = item.get("description", "") or "Generate a Python script that creates the requested presentation using python-pptx."
                        if "presentation" not in desc.lower() or "python" not in desc.lower():
                            desc = f"Generate a Python script that creates '{original}' using python-pptx. {desc}"
                        item["description"] = desc.strip()
                        self._log(f"[system] 🔧 Presentation target '{original}' rewritten to 'presentation_gen.py'.\n", "diff_info")

        if plan:
            threading.Thread(target=self._execute_files, args=(plan, last_user_msg, full), daemon=True).start()
        else:
            self.root.after(0, self._set_idle)

    def _log_diff(self, old_content, filename, new_path):
        """Compute and log a unified diff for a rewritten file."""
        if old_content is None:
            self._log(f"[diff] {filename}: new file\n", "diff_info")
            return
        try:
            with open(new_path, encoding="utf-8") as f:
                new_content = f.read()
            diff = list(difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"before/{filename}",
                tofile=f"after/{filename}",
                n=0
            ))
            if not diff:
                self._log(f"[diff] {filename}: no changes\n", "diff_info")
                return
            adds = sum(1 for l in diff if l.startswith("+") and not l.startswith("+++"))
            dels = sum(1 for l in diff if l.startswith("-") and not l.startswith("---"))
            self._log(f"[diff] {filename}  +{adds}  -{dels}\n", "diff_info")
            for line in diff[:40]:
                if line.startswith("+") and not line.startswith("+++"):
                    self._log(line, "diff_add")
                elif line.startswith("-") and not line.startswith("---"):
                    self._log(line, "diff_del")
        except Exception:
            pass

    def _execute_files(self, plan, last_user_msg="", full_bob_msg=""):
        total = len(plan)
        self._log(f"[execute] starting {total} action(s)\n")
        files = [i for i in plan if i.get("action") == "code"]
        ctx = self._get_project_context() # Load rules for the Goon
        self.root.after(0, self._start_phase, "Initializing", True)
        
        for idx, item in enumerate(plan):
            if self._stop_event.is_set():
                self._log("[execute] 🛑 Execution stopped by user\n", AMBER)
                self.root.after(0, self._set_idle)
                return
            fname = item.get("filename", "unknown")
            action = item.get("action", "code")
            _wtxt = f"Writing {fname} ({idx+1}/{total})"
            self.root.after(0, self._start_phase, _wtxt)
            
            if action == "mkdir":
                dir_name = item.get("filename") or item.get("directory", "unknown")
                dir_path = os.path.join(self.active_project_path, dir_name.replace("/", os.sep))
                try:
                    os.makedirs(dir_path, exist_ok=True)
                    self._log(f"[execute] 📁 created folder {dir_name}\n", "diff_add")
                except Exception as e:
                    self._log(f"[error] failed to create folder {dir_name}: {e}\n", RED)
                continue

            if action == "delete":
                self._log(f"[execute] deleting {fname}...\n")
                safe = os.path.join(self.active_project_path, fname.replace("/", os.sep))
                if os.path.exists(safe):
                    try:
                        if os.path.isfile(safe): os.remove(safe)
                        elif os.path.isdir(safe):
                            import shutil
                            shutil.rmtree(safe)
                        self._log(f"[execute] ✓ deleted {fname}\n", "diff_del")
                    except Exception as e:
                        self._log(f"[error] failed to delete {fname}: {e}\n", RED)
                continue

            old_content = None
            if fname.lower().endswith(".pptx"):
                self._log(f"[system] 🔧 Rewriting presentation code target '{fname}' to 'presentation_gen.py' for safe execution.\n", "diff_info")
                fname = "presentation_gen.py"

            full_path = os.path.join(self.active_project_path, fname.replace("/", os.sep))
            if os.path.exists(full_path):
                try:
                    with open(full_path, "r", encoding="utf-8") as f:
                        old_content = f.read()
                except Exception: pass

            self.root.after(0, self._open_live_editor, fname)
            
            if action == "read":
                self._log(f"[execute] 🔍 reading {fname} to chat...\n")
                if os.path.exists(full_path):
                    with open(full_path, "r", encoding="utf-8") as f:
                        data = f.read(20000)
                        self.root.after(0, self._append_chat, "System", f"CONTENT OF {fname}:\n---\n{data}\n---", FG2, tag="sys")
                else:
                    self.root.after(0, self._append_chat, "System", f"File {fname} not found.", RED, tag="sys")
                continue

            call_goon(item.get("description", ""), fname, self.active_project_path, 
                      self._log, self._stream_to_editor, rules_context=ctx,
                      stop_event=self._stop_event, full_bob_msg=full_bob_msg, 
                      last_user_msg=last_user_msg, agent_mode=self.agent_mode)
            self.root.after(0, self._sync_editor_from_disk, full_path)
            self._log_diff(old_content, fname, full_path)
            self.root.after(0, self._append_file_link, fname, full_path)
            # AUTO-RUN: Trigger if it's a presentation script (original or redirected)
            if "presentation" in fname.lower() or "slides" in fname.lower() or fname.endswith("_gen.py"):
                self.root.after(100, self._run_python_script, full_path)
        
        self.root.after(0, self._set_idle)

    def _run_python_script(self, path):
        """Executes a generated Python script to produce the final asset."""
        import subprocess
        try:
            self._log(f"[system] 🚀 Auto-executing {os.path.basename(path)}...\n", "diff_info")
            res = subprocess.run(["python", path], capture_output=True, text=True, cwd=os.path.dirname(path))
            if res.returncode == 0:
                self._log(f"[system] ✅ Deck generated successfully.\n", "diff_add")
                self.root.after(0, self._build_filetree)
            else:
                self._log(f"[error] Python Execution Failed:\n{res.stderr}\n", RED)
        except Exception as e:
            self._log(f"[error] Auto-run crashed: {e}\n", RED)
        self.root.after(0, self._refresh_tree)

        if not self.auto_review.get():
            self.root.after(0, self._set_idle)
            self.root.after(0, self._append_chat, "Bob", "Task complete. I've updated the files.", BOB_CLR)
            return

        max_reviews = 3
        for review_round in range(max_reviews):
            self._log(f"\n[review] round {review_round + 1}/{max_reviews}\n")
            _rmsg = f"🔍 Review round {review_round + 1}/3 — reading through the code..."
            self.root.after(0, self._append_chat, "Bob", _rmsg, FG2, "sys")
            self.root.after(0, self._start_bob_msg, "Bob (Reviewing)")

            file_contents = ""
            for item in files:
                safe = os.path.join(self.active_project_path,
                                    item["filename"].replace("/", os.sep))
                if os.path.exists(safe):
                    try:
                        self._log(f"[review] 🔍 reading {item['filename']}...\n")
                        with open(safe, encoding="utf-8") as f:
                            file_contents += f"\n\n--- {item['filename']} ---\n{f.read()}"
                    except Exception as e:
                        self._log(f"[review] ❌ could not read {item['filename']}: {e}\n")
                        
            compiler_feedback = ""
            if any(f.get("filename", "").endswith(".java") for f in files):
                if not self._java_exe:
                    self._java_exe, self._javac_exe = _pick_jdk()
                if self._javac_exe:
                    project_root = self.active_project_path
                    out_dir = os.path.join(project_root, ".bob_out")
                    os.makedirs(out_dir, exist_ok=True)
                    all_java = []
                    skip_dirs = {".bob_out", "build", ".gradle", ".idea", ".git"}
                    for root_dir, dirs, project_files in os.walk(project_root):
                        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in skip_dirs]
                        for f in project_files:
                            if f.endswith(".java"):
                                all_java.append(os.path.join(root_dir, f))
                    if all_java:
                        try:
                            self._log("[review] 🔨 auto-compiling to check for errors...\n")
                            result = subprocess.run(
                                [self._javac_exe, "-d", out_dir, "-encoding", "UTF-8"] + all_java,
                                capture_output=True, text=True, cwd=project_root
                            )
                            if result.returncode != 0:
                                compiler_feedback = f"\n\nCOMPILER ERROR (Must Fix):\n{result.stderr}\n"
                                err_count = len(result.stderr.splitlines())
                                self._log(f"[review] ❌ compilation failed ({err_count} lines of errors)\n", RED)
                                self._log(result.stderr[:500] + ("..." if len(result.stderr) > 500 else "") + "\n", RED)
                            else:
                                self._log("[review] ✅ compilation successful\n")
                                # Auto-run check for runtime errors if no stdin
                                needs_stdin = "Scanner" in file_contents or "System.in" in file_contents
                                if not needs_stdin:
                                    try:
                                        # attempt to run it to detect immediate crashes
                                        run_result = subprocess.run(
                                            [self._java_exe, "-cp", out_dir, files[0]["filename"].replace(".java","")],
                                            capture_output=True, text=True, cwd=project_root, timeout=2
                                        )
                                        if run_result.returncode != 0:
                                            compiler_feedback = f"\n\nRUNTIME ERROR (Must Fix):\n{run_result.stderr}\n"
                                            self._log("[review] runtime errors found, feeding to Bob\n")
                                    except subprocess.TimeoutExpired:
                                        pass # timeout just means it's running fine or waiting
                                    except Exception:
                                        pass
                        except Exception:
                            pass

            review_prompt = f"""The user originally asked for: "{last_user_msg}"
Did you fully implement what they asked for?

You just wrote these files. Review them carefully for:
- Satisfying the original request perfectly
- Syntax errors
- Mismatched IDs between XML and Java
- Missing methods or incomplete logic
- Any bugs that would prevent the app from running

Here are the files:
{file_contents}{compiler_feedback}

If everything looks correct, compiles cleanly, and satisfies the user, respond with exactly: SATISFIED

If there are issues (including compiler errors):
1. You MUST respond ONLY with a RAW JSON array of files to rewrite.
2. Use the standard action protocol: `[{"action":"code", "filename":"...", "description":"..."}]`
3. CRITICAL: No preamble, no markdown fences, no commentary, no 'error/fix' JSON objects. 
4. Output ONLY the JSON array starting with [ and ending with ].
5. DO NOT switch programming languages (e.g. keep Java if it's Java)."""

            review_messages = [
                {"role": "system", "content": SYSTEM_CHAT + (
                    f"\n\nANDROID PROJECT CONTEXT:\nPackage: {self.android_package}\n"
                    f"Use full paths like app/src/main/java/{self.android_package.replace('.','/')}/MainActivity.java"
                    if self.android_package else ""
                )},
                {"role": "user", "content": review_prompt}
            ]

            self.root.after(0, self._start_phase, f"Review Round {review_round + 1}/3", True)
            self._log(f"[review] Bob is reviewing...\n")
            review_full = ""
            try:
                response = ollama.chat(model=MODEL, messages=review_messages, stream=True)
                for chunk in response:
                    text = chunk["message"]["content"]
                    review_full += text
                    self.root.after(0, self._stream_bob, text)
                self.root.after(0, self._flush_aggregation)
            except Exception:
                err_trace = traceback.format_exc()
                self._log(f"[review] ❌ PYTHON FAILURE during Ollama call:\n{err_trace}\n", RED)
                self.root.after(0, self._flush_aggregation)
                self.root.after(0, self._set_idle)
                break

            self.root.after(0, self._finish_stream_only)

            if "SATISFIED" in review_full.upper():
                self._log("[review] Bob is satisfied!\n")
                self.root.after(0, self._append_chat, "Bob",
                               "\u2705 All good \u2014 no issues found.", FG2, "sys")
                break

            rewrite_plan  = extract_json_robust(review_full) or []
            rewrite_files = [i for i in rewrite_plan if i.get("action") == "code"]
            if rewrite_files:
                self._log(f"[review] rewriting {len(rewrite_files)} file(s)\n")
                for item in rewrite_files:
                    safe = os.path.join(self.active_project_path,
                                        item["filename"].replace("/", os.sep))
                    old_content = None
                    if os.path.exists(safe):
                        try:
                            with open(safe, encoding="utf-8") as f:
                                old_content = f.read()
                        except Exception:
                            pass
                    self.root.after(0, self._open_live_editor, item["filename"])
                    call_goon(item["description"], item["filename"],
                              self.active_project_path, self._log, self._stream_to_editor,
                              rules_context=ctx, stop_event=self._stop_event, full_bob_msg=review_full, last_user_msg=last_user_msg)
                    self.root.after(0, self._sync_editor_from_disk, safe)
                    self._log_diff(old_content, item["filename"], safe)
                self.root.after(0, self._refresh_tree)
                files = rewrite_files
            else:
                self._log("[review] no rewrites needed\n")
                break

        self.root.after(0, self._set_idle)
        # Only say done if no scripts are pending
        if not any(f["filename"].endswith(".py") for f in files):
            self.root.after(0, self._append_chat, "Bob", "Done! Review complete.", BOB_CLR)
        else:
            self.root.after(0, self._append_chat, "Bob", "Scripts written. Waiting for execution results...", FG2, tag="sys")

    def _finish_stream_only(self):
        if self._bob_buffer:
            self.chat_display.config(state="normal")
            tag = "thought" if self._in_thought else "body"
            self.chat_display.insert("end", self._bob_buffer, tag)
            self._bob_buffer = ""
        self.chat_display.config(state="normal")
        self.chat_display.insert("end", "\n", "body")
        self.chat_display.config(state="disabled")

    def _approve_plan(self):
        self.plan_bar.pack_forget()
        self.plan_mode.set(False)
        self.plan_btn.config(text="OFF", bg=BG3, fg=FG2)
        self._append_chat("Bob", "Plan approved — executing now...", FG2, tag="sys")
        self._log("[plan] approved\n")
        exec_msg = (
            "The user approved this plan. Execute it now.\n\n"
            "CRITICAL: Output ONLY the RAW JSON array following the system protocol. "
            "The 'description' in the JSON must be a BRIEF instruction for each file. "
            "DO NOT put the actual source code inside the JSON description.\n\n"
            f"PLAN TO EXECUTE:\n{self.plan_text}"
        )
        self.chat_history.append({"role": "user", "content": exec_msg})
        self._save_context()
        self._run_bob(exec_msg, inject=False)

    def _discard_plan(self):
        self.plan_bar.pack_forget()
        self.plan_text = ""
        self._append_chat("Bob", "Plan discarded. What do you want to change?", FG2, tag="sys")
        self._set_idle()

    def _append_chat(self, sender, msg, colour, tag="body"):
        self.chat_display.config(state="normal")
        label_tag = "you" if sender == "You" else "bob" if sender == "Bob" else "sys"
        self.chat_display.insert("end", f"\n{sender}\n", label_tag)
        self.chat_display.insert("end", f"{msg}\n", tag)
        self.chat_display.see("end")
        self.chat_display.config(state="disabled")

    def _append_file_link(self, filename, path):
        """Insert a clickable button into the chat to open a file."""
        self.chat_display.config(state="normal")
        self.chat_display.insert("end", "  ")
        
        is_binary = filename.lower().endswith((".pptx", ".docx", ".pdf", ".png", ".jpg"))
        
        def open_it():
            if is_binary:
                os.startfile(path)
            else:
                self._load_file(path)
        
        btn = tk.Button(self.chat_display, text=f"📂 Open {filename}", 
                        bg=BG3, fg=ACCENT, relief="flat", font=self.font_small,
                        cursor="hand2", padx=8, command=open_it)
        
        self.chat_display.window_create("end", window=btn)
        self.chat_display.insert("end", "\n")
        self.chat_display.see("end")
        self.chat_display.config(state="disabled")

    def _stop_generating(self):
        self._log("[system] 🛑 Stopping generation as requested...\n", AMBER)
        self._stop_event.set()
        self.stop_btn.config(state="disabled", text="Stopping...")
        # Schedule UI unfreeze after a short delay (enough for Ollama threads to notice the event)
        self.root.after(500, self._set_idle)

    def _set_idle(self):
        """Reset the UI to idle state and clear thinking markers."""
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONASTERISK)
        except Exception:
            pass
            
        self.busy = False
        self.status_dot.config(fg=GREEN)
        self.send_btn.config(state="normal")
        self.stop_btn.pack_forget()
        self.stop_btn.config(state="normal", text="Stop")
       
        # Robustly cancel any thinking animations
        if self._think_job:
            self.root.after_cancel(self._think_job)
            self._think_job = None
        
        # Explicitly clear the snippet label
        self.thinking_label.config(text="")
        
        self._update_linenos()
        self._sync_linenos()

        if self.current_file and self.current_file in self.tab_widgets:
            basename = os.path.basename(self.current_file)
            # Reload from disk to get the goon-written content
            try:
                with open(self.current_file, encoding="utf-8") as f:
                    content = f.read()
                self.tab_cache[self.current_file]         = content
                self.tab_saved_content[self.current_file] = content
                self.tab_widgets[self.current_file]["label"].config(
                    text=f"  {basename}  ")
            except Exception:
                pass

        self._update_breadcrumb()
        self._update_status()
        self._update_token_count()
        self._update_run_btn()   # always refresh visibility after idle
        self._update_export_btn()
        self._refresh_tree()
        self.root.after(300, self._highlight_current_file_in_tree)
        self.root.after(100, self._highlight_editor)

    def _show_export_menu(self):
        if not self.current_file or not self.current_file.endswith(".md"):
            return
            
        menu = tk.Menu(self.root, tearoff=0, bg=BG3, fg=FG)
        menu.add_command(label="Export as Word (.docx)", command=lambda: self._export_as_docx(self.current_file))
        menu.add_command(label="Export as PowerPoint (.pptx)", command=lambda: self._export_as_pptx(self.current_file))
        try:
            x = self._export_btn.winfo_rootx()
            y = self._export_btn.winfo_rooty() + self._export_btn.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _export_as_docx(self, md_path):
        try:
            from docx import Document
            doc = Document()
            with open(md_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            
            for line in lines:
                l = line.strip()
                if not l: continue
                if l.startswith("# "):
                    doc.add_heading(l[2:], level=0)
                elif l.startswith("## "):
                    doc.add_heading(l[3:], level=1)
                elif l.startswith("### "):
                    doc.add_heading(l[4:], level=2)
                else:
                    doc.add_paragraph(l)
            
            out_path = md_path.replace(".md", ".docx")
            doc.save(out_path)
            self._log(f"[office] exported to {out_path}\n", GREEN)
            self._append_chat("Bob", f"DOCX exported successfully: {os.path.basename(out_path)}", GREEN, tag="sys")
        except Exception as e:
            self._log(f"[office] docx export failed: {e}\n", RED)

    def _run_python_script(self, script_path):
        self._log(f"[python] running {os.path.basename(script_path)}...\n")
        import subprocess
        def runner():
            try:
                result = subprocess.run([sys.executable, script_path], cwd=os.path.dirname(script_path), capture_output=True, text=True)
                pptx_files = [f for f in os.listdir(os.path.dirname(script_path)) if f.lower().endswith(".pptx")]
                pptx_path = None
                if pptx_files:
                    pptx_files.sort(key=lambda name: os.path.getmtime(os.path.join(os.path.dirname(script_path), name)), reverse=True)
                    pptx_path = os.path.join(os.path.dirname(script_path), pptx_files[0])
                if result.returncode == 0:
                    if pptx_path and os.path.exists(pptx_path):
                        self.root.after(0, self._log, "[python] execution successful\n", GREEN)
                        self.root.after(0, self._append_chat, "System", f"✅ SUCCESS! The presentation has been generated: {os.path.basename(pptx_path)}", GREEN, tag="sys")
                        self.root.after(0, self._refresh_tree)
                        self.root.after(0, self._append_file_link, os.path.basename(pptx_path), pptx_path)
                    else:
                        self.root.after(0, self._log, "[python] execution successful, but no .pptx file was found in the project directory.\n", "error")
                        self.root.after(0, self._append_chat, "System", "Python completed successfully, but no .pptx file was generated.", RED, tag="sys")
                else:
                    self.root.after(0, self._log, f"[python] error: {result.stderr}\n", "error")
                    self.root.after(0, self._append_chat, "System", f"Python Error:\n{result.stderr}", RED, tag="sys")
            except Exception as e:
                self.root.after(0, self._log, f"[python] exception: {e}\n", RED)
            finally:
                self.root.after(0, self._stop_phase)
                self.root.after(0, self._set_idle)
        threading.Thread(target=runner, daemon=True).start()

    def _export_as_pptx(self, md_path):
        try:
            from pptx import Presentation
            prs = Presentation()
            with open(md_path, "r", encoding="utf-8") as f:
                content = f.read()
            
            # Simple splitter for slides
            slides = re.split(r'---|\n## ', content)
            for s in slides:
                s = s.strip()
                if not s: continue
                layout = prs.slide_layouts[1] # Title and Content
                slide = prs.slides.add_slide(layout)
                
                parts = s.split("\n", 1)
                slide.shapes.title.text = parts[0].strip("# ")
                if len(parts) > 1:
                    slide.placeholders[1].text = parts[1].strip()
            
            out_path = md_path.replace(".md", ".pptx")
            prs.save(out_path)
            self._log(f"[office] exported to {out_path}\n", GREEN)
            self._append_chat("Bob", f"PPTX exported successfully: {os.path.basename(out_path)}", GREEN, tag="sys")
        except Exception as e:
            self._log(f"[office] pptx export failed: {e}\n", RED)

    def _show_md_preview(self):
        if not self.current_file or not self.current_file.endswith(".md"):
            return
            
        win = tk.Toplevel(self.root)
        self._set_dark_titlebar(win)
        win.title(f"Preview: {os.path.basename(self.current_file)}")
        win.geometry("800x900")
        win.configure(bg=BG)
        
        display = tk.Text(win, bg=BG, fg=FG, font=self.font_ui, 
                          padx=40, pady=40, relief="flat", wrap="word")
        display.pack(fill="both", expand=True)
        
        # Tags for basic markdown rendering
        display.tag_configure("h1", font=(self.font_ui.actual("family"), 20, "bold"), spacing3=15)
        display.tag_configure("h2", font=(self.font_ui.actual("family"), 16, "bold"), spacing3=10, spacing1=20)
        display.tag_configure("bold", font=(self.font_ui.actual("family"), 10, "bold"))
        display.tag_configure("hr", background=BORDER, font=(self.font_ui.actual("family"), 1))

        content = self.editor.get("1.0", "end-1c")
        lines = content.split("\n")
        
        for line in lines:
            if line.startswith("# "):
                display.insert("end", line[2:] + "\n", "h1")
            elif line.startswith("## "):
                display.insert("end", line[3:] + "\n", "h2")
            elif line.startswith("---"):
                display.insert("end", "\n \n", "hr")
            else:
                # Basic bold search
                parts = re.split(r'(\*\*.*?\*\*)', line)
                for p in parts:
                    if p.startswith("**") and p.endswith("**"):
                        display.insert("end", p[2:-2], "bold")
                    else:
                        display.insert("end", p)
                display.insert("end", "\n")
        
        display.config(state="disabled")

    # ── Log / Terminal ─────────────────────────────────────────────────────────
    def _log(self, text, tag=None):
        self.log_queue.put((text, tag))

    def _poll_log(self):
        try:
            while True:
                item = self.log_queue.get_nowait()
                text, tag = item if isinstance(item, tuple) else (item, None)
                self.terminal.config(state="normal")
                
                # Determine tag for coloring
                display_tag = tag if tag else "body"
                
                # Check for "Done!" or errors to update status bar
                if "Done!" in text:
                    self.status_label.config(text="Status: Done!", fg=ACCENT)
                elif "[error]" in text or "Traceback" in text:
                    self.status_label.config(text="Status: Execution Error", fg=RED)
                    display_tag = "error"

                ts = time.strftime("[%H:%M:%S] ")
                self.terminal.insert("end", ts, "timestamp")
                self.terminal.insert("end", text, display_tag)
                self.terminal.see("end")
                self.terminal.config(state="disabled")
        except queue.Empty:
            pass
        self.root.after(50, self._poll_log)

    def _clear_log(self):
        self.terminal.config(state="normal")
        self.terminal.delete("1.0", "end")
        self.terminal.config(state="disabled")

    # ── Live editor streaming ──────────────────────────────────────────────────
    def _open_live_editor(self, filename):
        self._lineno_counter = 0
        self.editor.config(state="normal")
        self.editor.delete("1.0", "end")

        path = os.path.join(self.active_project_path, filename.replace("/", os.sep))
        self.current_file = path

        self._open_tab(path)
        self._hide_welcome()
        if path in self.tab_widgets:
            basename = os.path.basename(path)
            self.tab_widgets[path]["label"].config(text=f"  ✍ {basename}  ")

        self.tab_cache[path] = ""
        self._update_breadcrumb()
        self._update_linenos()

    def _sync_editor_from_disk(self, path):
        """Reload editor + cache from the clean file on disk (strips markdown fences)."""
        if not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                clean = f.read()
        except Exception:
            return
        # Update the cache with the clean content
        self.tab_cache[path] = clean
        self.tab_saved_content[path] = clean
        # If the user is viewing this file, refresh the editor
        if self.current_file == path:
            self.editor.config(state="normal")
            self.editor.delete("1.0", "end")
            self.editor.insert("1.0", clean)
            self.editor.see("1.0")
            self._update_linenos()
            self._highlight_editor()
        # Restore normal tab label (remove the ✍ writing indicator)
        if path in self.tab_widgets:
            basename = os.path.basename(path)
            self.tab_widgets[path]["label"].config(text=f"  {basename}  ")

    def _stream_to_editor(self, text, target_path):
        self.root.after(0, self._editor_insert, text, target_path)

    def _editor_insert(self, text, target_path):
        # Update cache incrementally for the intended file always
        self.tab_cache[target_path] = self.tab_cache.get(target_path, "") + text
        
        # Only touch the UI if the user is currently looking at this file
        if self.current_file == target_path:
            self.editor.config(state="normal")
            self.editor.insert("end", text)
            self.editor.see("end")
            
        self._lineno_counter += 1
        if self._lineno_counter % 20 == 0 and self.current_file == target_path:
            self._update_linenos()


    # ── Autocomplete ──────────────────────────────────────────────────────────
    def _show_autocomplete(self):
        if self._ac_dlg: self._hide_autocomplete()
        
        # Get cursor position in pixels
        try:
            x, y, w, h = self.editor.bbox("insert")
            root_x = self.editor.winfo_rootx() + x
            root_y = self.editor.winfo_rooty() + y + h
        except: return

        self._ac_dlg = tk.Toplevel(self.root)
        self._ac_dlg.overrideredirect(True)
        self._ac_dlg.geometry(f"+{root_x}+{root_y}")
        self._ac_dlg.configure(bg=BG3, bd=1, highlightbackground=BORDER, highlightthickness=1)
        
        self._ac_list = tk.Listbox(self._ac_dlg, bg=BG3, fg=FG, font=self.font_small,
                                    borderwidth=0, highlightthickness=0,
                                    selectbackground=ACCENT, selectforeground="#000",
                                    width=30, height=8)
        self._ac_list.pack()
        self._update_autocomplete()
        
        if self._ac_list.size() == 0:
            self._hide_autocomplete()
        else:
            self._ac_list.selection_set(0)

    def _update_autocomplete(self):
        if not self._ac_dlg: return
        
        # Get word behind cursor
        idx = self.editor.index("insert")
        line_start = f"{idx.split('.')[0]}.0"
        text = self.editor.get(line_start, idx)
        match = re.search(r"(\w+)$", text)
        prefix = match.group(1).lower() if match else ""
        
        # Collect options
        options = set()
        # 1. Keywords
        for k in self.JAVA_KEYWORDS:
            if k.lower().startswith(prefix): options.add(k)
        
        # 2. Local context (regex lexer)
        full_text = self.editor.get("1.0", "end")
        tokens = re.findall(r"\b[a-zA-Z_]\w*\b", full_text)
        for t in tokens:
            if len(t) > 3 and t.lower().startswith(prefix) and t not in self.JAVA_KEYWORDS:
                options.add(t)
        
        # 3. Special cases (System.out, Scanner, etc.)
        if text.endswith("."):
            if "System.out" in text:
                options = {"println", "print", "printf"}
            elif "Scanner" in text or "sc." in text:
                options = {"nextInt", "nextLine", "next", "nextDouble", "close"}
        
        sorted_opts = sorted(list(options))
        self._ac_list.delete(0, "end")
        for opt in sorted_opts:
            self._ac_list.insert("end", opt)
            
        if self._ac_list.size() == 0:
            self._hide_autocomplete()
        else:
            self._ac_list.selection_clear(0, "end")
            self._ac_list.selection_set(0)

    def _commit_autocomplete(self):
        if not self._ac_list: return
        sel = self._ac_list.curselection()
        if not sel: return
        word = self._ac_list.get(sel[0])
        
        idx = self.editor.index("insert")
        line_start = f"{idx.split('.')[0]}.0"
        text = self.editor.get(line_start, idx)
        
        # Replace the current partial word
        match = re.search(r"(\w+)$", text)
        if match:
            start_ptr = f"{idx.split('.')[0]}.{match.start()}"
            self.editor.delete(start_ptr, "insert")
        
        self.editor.insert("insert", word)
        self._hide_autocomplete()

    def _hide_autocomplete(self):
        if self._ac_dlg:
            self._ac_dlg.destroy()
            self._ac_dlg = None
            self._ac_list = None


    def _scaffold_android(self, path, name, package):
        """Full Android project scaffolding using template files with substitution."""
        self.android_package = package
        meta = {"name": name, "package": package, "type": "android"}
        meta_path = os.path.join(path, ".bob_meta.json")
        template_dir = os.path.join(WORKSPACE, "bob_studio", ".bob", "templates", "android", "default")
        
        try:
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f)
            
            # Copy template files if they exist, otherwise create structure manually
            if os.path.exists(template_dir):
                files_copied = 0
                for root, dirs, files in os.walk(template_dir):
                    for f in files:
                        src = os.path.join(root, f)
                        rel = os.path.relpath(src, template_dir)
                        dst = os.path.join(path, rel)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        
                        with open(src, "r", encoding="utf-8") as fin:
                            content = fin.read()
                        # Substitute placeholders
                        content = content.replace("{PACKAGE}", package)
                        content = content.replace("{APP_NAME}", name)
                        pkg_path = package.replace(".", "/")
                        content = content.replace("{PKG_PATH}", pkg_path)
                        
                        # For .java files, fix the directory to match package
                        if f.endswith(".java"):
                            # Construct correct package path
                            correct_dir = os.path.join(path, "app", "src", "main", "java", pkg_path)
                            os.makedirs(correct_dir, exist_ok=True)
                            dst = os.path.join(correct_dir, f)
                        
                        with open(dst, "w", encoding="utf-8") as fout:
                            fout.write(content)
                        files_copied += 1
                
                self._log(f"[android] scaffolded {files_copied} files from templates for {package}\n")
            else:
                # Fallback: create minimal structure
                pkg_rel = package.replace(".", os.sep)
                java_path = os.path.join(path, "app", "src", "main", "java", pkg_rel)
                res_path  = os.path.join(path, "app", "src", "main", "res", "layout")
                os.makedirs(java_path, exist_ok=True)
                os.makedirs(res_path, exist_ok=True)
                self._log(f"[android] directories created (no templates) for {package}\n")
                
        except Exception as e:
            self._log(f"[android] failed to initialize meta: {e}\n", RED)


# ── Entry point ───────────────────────────────────────────────────────────────
if __name__ == "__main__":
    root = tk.Tk()
    try:
        from ctypes import windll, byref, sizeof, c_int
        HWND = windll.user32.GetParent(root.winfo_id())
        windll.dwmapi.DwmSetWindowAttribute(HWND, 20, byref(c_int(1)), sizeof(c_int))
    except Exception:
        pass
    app = BobStudio(root)
    root.mainloop()