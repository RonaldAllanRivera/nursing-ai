// The trace view's glossary chip and the "Ambiguous term — check" flag against the mock API, at
// 375, 768 and 1280 px. The mock drafts a glossary note (SYNTHETIC; src/mocks/fixtures/glossary.ts)
// when the nurse saves exactly its rough note. The mock keeps its state in the page, so the note
// is reached the way a nurse reaches it.
import { expect, test, type Page } from "@playwright/test";
import {
  card,
  expectNoViolationsDayAndNight,
  line,
  noSidewaysScroll,
  openPatient,
  pageStatus,
  shot,
  tabTo,
} from "./helpers.ts";

// Keep in step with GLOSSARY_ROUGH_NOTE in src/mocks/fixtures/glossary.ts (e2e can not import app code).
const GLOSSARY_NOTE = "pt c/o hilo since 2am. HR 112, BP 90/60. MS reviewed with MD.";

const HILO_LINE = /^Reports dizziness since 2 AM/;
const BOTH_LINE = /^HR 121 bpm after MS/;
const FLAGGED_LINE = /^MS reviewed with the physician/;

async function openGlossaryNote(page: Page) {
  await openPatient(page);
  await page.getByLabel("Your note").fill(GLOSSARY_NOTE);
  await page.getByRole("button", { name: "Save note" }).click();
  await expect(page).toHaveURL(/\/notes\/[0-9a-f-]{36}$/, { timeout: 8000 });
  await expect(page.getByRole("heading", { name: "Your note" })).toBeVisible();
}

test("a line the glossary explained shows its chip, and no flag", async ({ page }) => {
  await openGlossaryNote(page);
  await line(page, HILO_LINE).click();
  await expect(card(page).getByText("hilo = dizziness · glossary")).toBeVisible();
  await expect(card(page).getByText("Ambiguous term — check")).toHaveCount(0);
  await expect(card(page).getByRole("group", { name: /Meaning of/ })).toHaveCount(0);
  await shot(page, "glossary-chip");
  await noSidewaysScroll(page);
  await expectNoViolationsDayAndNight(page);
});

test("a line that differs in a number and has a two-meaning term shows both, and never picks a meaning", async ({
  page,
}) => {
  await openGlossaryNote(page);
  await line(page, BOTH_LINE).click();
  const trace = card(page);
  await expect(trace.getByRole("heading", { name: "Number differs" })).toBeVisible();
  await expect(trace.getByText("Ambiguous term — check")).toBeVisible();
  await expect(trace.getByText(/has more than one meaning in the glossary/)).toContainText(
    "morphine sulfate, magnesium sulfate or mental status (how alert she is). Which did you mean?",
  );
  await expect(
    trace.getByText(
      "MS = morphine sulfate or magnesium sulfate or mental status (how alert she is) · glossary",
    ),
  ).toBeVisible();
  // One click must not settle a different problem: a line that also differs in a number has no
  // meaning buttons (she uses Edit line); nothing was changed for her.
  await expect(trace.getByRole("group", { name: "Meaning of MS" })).toHaveCount(0);
  await expect(trace.getByRole("button", { name: "Edit line" })).toBeVisible();
  await expect(line(page, BOTH_LINE)).toContainText("HR 121 bpm after MS.");
  await shot(page, "glossary-both");
  await noSidewaysScroll(page);
  await expectNoViolationsDayAndNight(page);

  // Fixing the number settles the number only: the flag stays beside "Edited by you".
  await trace.getByRole("button", { name: "Use 112 from your note" }).click();
  await expect(line(page, /^HR 112 bpm after MS/)).toContainText("Edited by you");
  await expect(trace.getByRole("heading", { name: "Edited by you" })).toBeVisible();
  await expect(trace.getByText("Ambiguous term — check")).toBeVisible();
  await shot(page, "glossary-edited-flag");
  await noSidewaysScroll(page);
  await expectNoViolationsDayAndNight(page);
});

test("by keyboard: reach the flagged line, read the flag, choose a meaning", async ({ page }) => {
  await openGlossaryNote(page);
  const first = line(page, /^Dizziness with low blood pressure/);
  await tabTo(page, first, 40);
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await page.keyboard.press("ArrowDown");
  await expect(line(page, FLAGGED_LINE)).toBeFocused();
  await expect(page).toHaveURL(/\?line=g1-D3$/);
  await expect(card(page).getByText("Ambiguous term — check")).toBeVisible();
  await expect(card(page).getByRole("heading", { name: "Source found" })).toBeVisible();
  await shot(page, "glossary-flag");

  // Small screen: the drawer scrolls, and the meaning group and the line's own actions can be reached in it.
  const group = card(page).getByRole("group", { name: "Meaning of MS" });
  await expect(group.getByRole("button")).toHaveText([
    "Morphine sulfate",
    "Magnesium sulfate",
    "Mental status",
  ]);
  await group.scrollIntoViewIfNeeded();
  await expect(card(page).getByText("Write the meaning into this line:")).toBeInViewport();
  await expect(group).toBeInViewport();
  const edit = card(page).getByRole("button", { name: "Edit line" });
  await edit.scrollIntoViewIfNeeded();
  await expect(edit).toBeInViewport();

  // The card comes before the draft in the page: shift-Tab back to the choice.
  const choice = card(page).getByRole("button", { name: "Mental status" });
  for (let i = 0; i < 40; i++) {
    if (await choice.evaluate((el) => el === document.activeElement)) break;
    await page.keyboard.press("Shift+Tab");
  }
  await expect(choice).toBeFocused();
  await page.keyboard.press("Enter");

  await expect(line(page, /^MS \(mental status\) reviewed with the physician/)).toContainText(
    "Edited by you",
  );
  await expect(pageStatus(page)).toContainText("mental status");
  await expect(line(page, /^MS \(mental status\) reviewed/)).toBeFocused();
  await expect(card(page).getByText("Ambiguous term — check")).toHaveCount(0);
  await noSidewaysScroll(page);
});

test("the flagged line counts toward the lines left until she settles it", async ({ page }) => {
  await openGlossaryNote(page);
  // The Focus (AI wording), D2 (number) and the flagged D3, which the code found a source for.
  await expect(page.getByText("3 lines need you before you sign.")).toBeVisible();
  // The draft list shows why D3 is counted: the flag beside its "Source found".
  await expect(line(page, FLAGGED_LINE)).toContainText("Source found");
  await expect(line(page, FLAGGED_LINE)).toContainText("Ambiguous term — check");
  await expect(line(page, HILO_LINE)).not.toContainText("Ambiguous term — check");
  await shot(page, "glossary-list-flag");
  await noSidewaysScroll(page);
  await expectNoViolationsDayAndNight(page);
  await line(page, FLAGGED_LINE).click();
  await card(page).getByRole("button", { name: "Magnesium sulfate" }).click();
  await expect(page.getByText("2 lines need you before you sign.")).toBeVisible();
  await expect(line(page, /^MS \(magnesium sulfate\) reviewed/)).not.toContainText(
    "Ambiguous term — check",
  );
});
