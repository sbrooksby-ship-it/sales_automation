import os
import pickle
import re
from datetime import datetime
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload
from playwright.sync_api import sync_playwright

# --- CONFIGURATION & ENV VARS ---
FIVE9_USER = os.environ.get("FIVE9_USER")
FIVE9_PASS = os.environ.get("FIVE9_PASS")

# Target Google Drive Folder ID
GOOGLE_FOLDER_ID = "10fCNy7z2nqxbIzGFwP7cRrYQm6PK--zp"
CLIENT_SECRET_FILE = "client_secret.json"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

# Exact Looker checkbox IDs & names from your Playwright recording for Skill Name:
# -569451958 = "Customer Sales"
# -82805172  = "New Sales"
TARGET_SKILL_IDS_AND_NAMES = [
    ("-569451958", "Customer Sales"),
    ("-82805172", "New Sales"),
]

# Exact Looker checkbox IDs you selected to EXCLUDE in Disposition Name:
EXCLUDED_DISPOSITION_IDS = [
    "2085989673",
    "898302833",
    "-331799546",
    "548446974",
    "75779",
    "-1670000171",
    "-688236928",
    "1917852010",
    "-1500163132",
]

# Fallback keywords to exclude in Disposition Name if an ID isn't present that day
EXCLUDED_DISPOSITION_TEXTS = [
    "1st Attempt - No Answer",
    "Call Muted",
    "Call Drop",
]


def get_drive_service():
    """Authenticates using stored token or refreshes it safely without hanging CI workflows."""
    creds = None

    if os.path.exists("token.pickle") and os.path.getsize("token.pickle") > 0:
        try:
            with open("token.pickle", "rb") as token:
                creds = pickle.load(token)
        except Exception as e:
            print(f"Error loading token.pickle: {e}", flush=True)
            creds = None
    else:
        raise RuntimeError("token.pickle is missing or 0 bytes! Check TOKEN_PICKLE_B64 in GitHub Secrets.")

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                print("Google OAuth token expired. Refreshing token...", flush=True)
                creds.refresh(Request())
                with open("token.pickle", "wb") as token:
                    pickle.dump(creds, token)
                print("Google OAuth token refreshed successfully.", flush=True)
            except Exception as refresh_err:
                raise RuntimeError(
                    f"Failed to refresh Google OAuth token: {refresh_err}. Please re-generate token.pickle locally."
                )
        else:
            raise RuntimeError(
                "Google OAuth credentials invalid/missing refresh_token. Re-generate TOKEN_PICKLE_B64 locally."
            )

    return build("drive", "v3", credentials=creds)


def is_already_in_drive(drive_service, call_id):
    """Checks the target folder to avoid downloading duplicates."""
    query = f"'{GOOGLE_FOLDER_ID}' in parents and name contains '{call_id}' and trashed = false"
    results = drive_service.files().list(q=query, fields="files(id, name)").execute()
    files = results.get("files", [])
    return len(files) > 0


def upload_transcript_to_drive(drive_service, file_name, text_content):
    """Uploads transcript text directly from memory into Google Drive."""
    file_metadata = {
        "name": file_name,
        "parents": [GOOGLE_FOLDER_ID]
    }
    media = MediaInMemoryUpload(text_content.encode("utf-8"), mimetype="text/plain")
    uploaded_file = drive_service.files().create(
        body=file_metadata,
        media_body=media,
        fields="id"
    ).execute()
    print(f"Uploaded '{file_name}' to Drive. (ID: {uploaded_file.get('id')})", flush=True)


def run_hourly_extraction():
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Launching Playwright browser...", flush=True)
    drive_service = get_drive_service()

    with sync_playwright() as p:
        headless_mode = os.environ.get("HEADLESS_MODE", "true").lower() == "true"
        browser = p.chromium.launch(headless=headless_mode)

        if os.path.exists("state.json"):
            context = browser.new_context(storage_state="state.json", accept_downloads=True)
        else:
            context = browser.new_context(accept_downloads=True)

        page = context.new_page()

        try:
            print("Navigating to Five9 Admin Console...", flush=True)
            page.goto("https://admin.us.five9.net/", wait_until="networkidle")
            page.wait_for_timeout(3000)

            # --- LOGIN DETECTOR ---
            dashboard_visible = page.get_by_text("AI Insights").first.is_visible()

            if not dashboard_visible:
                print("Dashboard not found. Login required. Entering credentials...", flush=True)
                page.get_by_test_id("input").click()
                page.get_by_test_id("input").fill(FIVE9_USER)
                page.get_by_role("button", name="Next").click()
                page.wait_for_timeout(2000)

                password_field = page.get_by_role("textbox", name=re.compile("Password"))
                password_field.click()
                password_field.fill(FIVE9_PASS)

                page.get_by_role("button", name="Sign In").click()

                print("Credentials submitted. Waiting for dashboard...", flush=True)
                page.wait_for_timeout(8000)

                context.storage_state(path="state.json")
                print("Login complete. Saved updated session state.", flush=True)
            else:
                print("Active session detected! AI Insights is visible.", flush=True)

            print("Navigating to AI Insights...", flush=True)
            ai_card = page.locator("div").filter(
                has_text=re.compile(r"^AI InsightsExplore actionable AI-driven analytics$")
            ).first
            if ai_card.count() > 0 and ai_card.is_visible():
                ai_card.click()
                page.wait_for_timeout(5000)
            else:
                page.goto("https://admin.us.five9.net/ai-insights", wait_until="domcontentloaded")
                page.wait_for_timeout(6000)

            # --- DEFINE IFRAME HIERARCHY (Matches exact codegen chain) ---
            ai_frame = page.locator('iframe[title="AI Insights"]').content_frame
            transcripts_frame = ai_frame.locator("#Transcripts").content_frame
            grid_frame = transcripts_frame.locator("iframe").content_frame

            print("Navigating to Transcripts tab...", flush=True)
            ai_frame.get_by_role("menuitem", name="Transcripts").click()
            page.wait_for_timeout(6000)

            # --- APPLY CUSTOM FILTERS ---
            print("Applying custom filters...", flush=True)

            # 1. Start Date Filter ("Last 7 Days" / "Last 30 Days" -> "Today")
            print("Setting Start Date filter to 'Today'...", flush=True)
            date_btn = grid_frame.get_by_role(
                "button", name=re.compile(r"Last \d+ Days|Today|Yesterday|Start Date", re.I)
            ).first
            date_btn.wait_for(state="visible", timeout=15000)
            date_btn.click()
            page.wait_for_timeout(800)
            grid_frame.get_by_role("menuitem", name="Today").click()
            page.wait_for_timeout(1500)

            # 2. Skill Name Filter (filter-token.nth(4) -> "Customer Sales" & "New Sales")
            print("Selecting Skills: 'Customer Sales' and 'New Sales'...", flush=True)
            skill_token = grid_frame.get_by_test_id("filter-token").nth(4)
            skill_token.wait_for(state="visible", timeout=15000)
            skill_token.click()
            page.wait_for_timeout(1000)

            skill_combo = grid_frame.get_by_role("combobox", name="any value")
            skill_combo.wait_for(state="visible", timeout=10000)
            skill_combo.click()
            # Wait for Looker to finish loading the async dropdown options
            grid_frame.locator(".FauxCheckbox-sc-1yuna8r-0, [role='option']").first.wait_for(
                state="visible", timeout=10000
            )
            page.wait_for_timeout(800)

            selected_skills = 0
            for item_id, skill_name in TARGET_SKILL_IDS_AND_NAMES:
                checkbox_svg = grid_frame.locator(f'[id="{item_id}"] svg').first
                if checkbox_svg.count() > 0:
                    checkbox_svg.scroll_into_view_if_needed()
                    checkbox_svg.click(force=True)
                    print(f"  Checked Skill: {skill_name} (id={item_id})", flush=True)
                    selected_skills += 1
                    page.wait_for_timeout(400)
                else:
                    # Fallback by exact text in case ID isn't rendered yet or needs filtering
                    skill_combo.fill(skill_name)
                    page.wait_for_timeout(800)
                    fallback_box = grid_frame.locator(f'[id="{item_id}"] svg').first
                    if fallback_box.count() > 0:
                        fallback_box.click(force=True)
                        print(f"  Checked Skill via search: {skill_name}", flush=True)
                        selected_skills += 1
                    else:
                        print(f"  Note: '{skill_name}' has 0 calls so far today (not in active list).", flush=True)
                    skill_combo.fill("")
                    page.wait_for_timeout(500)

            grid_frame.get_by_role("button", name="Done").click()
            page.wait_for_timeout(1200)

            if selected_skills == 0:
                print("No 'Customer Sales' or 'New Sales' calls exist yet for Today. Exiting cleanly.", flush=True)
                return

            # 3. Talk Time Filter (>= 180 seconds)
            print("Setting Talk Time filter to >= 180 seconds...", flush=True)
            try:
                tt_btn = grid_frame.get_by_role("button", name=re.compile(r"is >=|Talk Time", re.I)).first
                if tt_btn.is_visible():
                    tt_btn.click()
                    page.wait_for_timeout(600)
                    num_input = grid_frame.get_by_test_id("single-number")
                    num_input.click()
                    num_input.fill("180")
                    page.wait_for_timeout(500)
                    done_tt = grid_frame.get_by_role("button", name="Done")
                    if done_tt.count() > 0 and done_tt.first.is_visible():
                        done_tt.first.click()
                    else:
                        page.keyboard.press("Escape")
                    page.wait_for_timeout(1000)
            except Exception as e_tt:
                print(f"Talk Time filter note: {e_tt}", flush=True)

            # 4. Disposition Name Filter -> Switch to "doesn't contain" and exclude unwanted dispositions
            print("Setting Disposition Name exclusions ('doesn't contain')...", flush=True)
            try:
                # Find the Disposition Name pill (either via its header or the remaining 'is any value' button)
                disp_header = grid_frame.get_by_text("Disposition Name", exact=True).first
                if disp_header.count() > 0 and disp_header.is_visible():
                    disp_header.locator("xpath=following::button[1]").click()
                else:
                    grid_frame.get_by_role("button", name="is any value").last.click()
                page.wait_for_timeout(1000)

                # Switch condition operator combobox ("contains" / "is") -> "doesn't contain"
                op_combo = grid_frame.get_by_role("combobox").nth(1)
                if op_combo.count() > 0 and op_combo.is_visible():
                    op_combo.click()
                    page.wait_for_timeout(500)
                    dont_contain_opt = grid_frame.get_by_text("doesn't contain", exact=True).first
                    if dont_contain_opt.count() > 0 and dont_contain_opt.is_visible():
                        dont_contain_opt.click()
                        page.wait_for_timeout(600)
                else:
                    # Fallback if operator is first combobox
                    dont_contain_text = grid_frame.get_by_text(re.compile(r"^contains$|^is$", re.I)).first
                    if dont_contain_text.count() > 0 and dont_contain_text.is_visible():
                        dont_contain_text.click()
                        page.wait_for_timeout(500)
                        grid_frame.get_by_text("doesn't contain", exact=True).first.click()
                        page.wait_for_timeout(600)

                # Open the 'any value' disposition checklist
                disp_combo = grid_frame.get_by_role("combobox", name="any value")
                disp_combo.wait_for(state="visible", timeout=10000)
                disp_combo.click()
                page.wait_for_timeout(1200)

                # Check the first item if it matched your recording (.FauxCheckbox...first) plus all recorded IDs
                checked_exclusions = 0
                for disp_id in EXCLUDED_DISPOSITION_IDS:
                    box = grid_frame.locator(f'[id="{disp_id}"] svg').first
                    if box.count() > 0:
                        box.scroll_into_view_if_needed()
                        box.click(force=True)
                        checked_exclusions += 1
                        page.wait_for_timeout(250)

                # Also check by text for any of the first exclusions (e.g. '1st Attempt - No Answer') if not caught by ID
                for disp_text in EXCLUDED_DISPOSITION_TEXTS:
                    row = grid_frame.locator("li, [role='option'], div").filter(
                        has_text=re.compile(f"^{re.escape(disp_text)}$")
                    ).locator("svg").first
                    # Avoid double-toggling if already selected in token summary
                    already_selected = grid_frame.get_by_text(f"{disp_text}Delete").count() > 0
                    if not already_selected and row.count() > 0:
                        row.scroll_into_view_if_needed()
                        row.click(force=True)
                        checked_exclusions += 1
                        page.wait_for_timeout(250)

                print(f"  Checked {checked_exclusions} excluded dispositions.", flush=True)
                grid_frame.get_by_role("button", name="Done").click()
                page.wait_for_timeout(1000)
            except Exception as e_disp:
                print(f"Disposition exclusion note: {e_disp}", flush=True)
                page.keyboard.press("Escape")

            # 5. Click "Update" to refresh the table with all applied filters!
            print("Clicking 'Update' to apply filters to the grid...", flush=True)
            update_btn = grid_frame.get_by_role("button", name="Update")
            update_btn.wait_for(state="visible", timeout=15000)
            update_btn.click()

            print("Waiting for filtered grid to reload...", flush=True)
            page.wait_for_timeout(7000)
            page.screenshot(path="filters_applied.png")

            # --- ITERATIVE SCROLL AND PROCESS LOOP ---
            print("Processing virtualized grid items...", flush=True)
            processed_call_ids = set()
            consecutive_empty_scrolls = 0

            while consecutive_empty_scrolls < 8:
                visible_ids = grid_frame.locator("button, a, [role='gridcell'], [role='button'], .ag-cell").evaluate_all(r"""
                    (elements) => elements
                        .map(el => el.innerText.trim())
                        .map(text => {
                            let match = text.match(/\b(\d{7})\b/);
                            return match ? match[1] : null;
                        })
                        .filter(id => id !== null)
                """)

                unprocessed_ids = [cid for cid in visible_ids if cid not in processed_call_ids]

                if unprocessed_ids:
                    call_id = unprocessed_ids[0]
                    processed_call_ids.add(call_id)
                    consecutive_empty_scrolls = 0

                    print(f"\n--- Processing Call ID: {call_id} ---", flush=True)

                    if is_already_in_drive(drive_service, call_id):
                        print(f"Skipping Call ID {call_id} (Already exists in Google Drive).", flush=True)
                        continue

                    try:
                        btn = grid_frame.get_by_role("button", name=re.compile(call_id)).first
                        btn.scroll_into_view_if_needed()
                        btn.click(force=True)
                        page.wait_for_timeout(1500)

                        view_btn = grid_frame.get_by_role("menuitem", name=re.compile("Explore View Transcript|View Transcript"))
                        view_btn.click()

                        # --- LOAD TIME ALLOWANCE FOR TRANSCRIPTS ---
                        print(f"Waiting 5 seconds for Call ID {call_id} transcript to load...", flush=True)
                        page.wait_for_timeout(5000)

                        transcripts_frame.get_by_test_id("Dropdown").get_by_role("button", name="Transcript").click()
                        page.wait_for_timeout(1000)

                        with page.expect_download(timeout=20000) as download_info:
                            transcripts_frame.get_by_role("menuitem", name="Download Transcript").click()

                        download = download_info.value
                        temp_filepath = os.path.join(os.getcwd(), download.suggested_filename)
                        download.save_as(temp_filepath)

                        with open(temp_filepath, "r", encoding="utf-8") as f:
                            file_content = f.read()

                        upload_transcript_to_drive(drive_service, download.suggested_filename, file_content)
                        os.remove(temp_filepath)

                        close_btn = transcripts_frame.get_by_role("button", name="Close")
                        cancel_btn = transcripts_frame.get_by_role("button", name="Cancel")

                        if close_btn.count() > 0 and close_btn.first.is_visible():
                            close_btn.first.click()
                        elif cancel_btn.count() > 0 and cancel_btn.first.is_visible():
                            cancel_btn.first.click()
                        else:
                            page.keyboard.press("Escape")

                        page.wait_for_timeout(1500)

                    except Exception as ex:
                        print(f"Failed to process Call ID {call_id}. Error: {ex}", flush=True)
                        if not page.is_closed():
                            page.keyboard.press("Escape")
                            page.wait_for_timeout(1500)

                else:
                    print("No new calls visible. Scrolling down to load more...", flush=True)
                    grid_frame.locator("body").click(force=True)
                    page.mouse.wheel(delta_x=0, delta_y=600)

                    consecutive_empty_scrolls += 1
                    page.wait_for_timeout(3000)

            print(f"\nSUCCESS! Completed extraction. Processed {len(processed_call_ids)} total calls.", flush=True)

        except Exception as e:
            print(f"Scraper aborted due to error: {e}", flush=True)
            if not page.is_closed():
                page.screenshot(path="error_screenshot.png")
            raise

        finally:
            browser.close()


if __name__ == "__main__":
    run_hourly_extraction()
