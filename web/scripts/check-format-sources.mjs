#!/usr/bin/env node
// Checks for web/lib/formatSources.ts (ownchart#137).
//
// Usage: node --test web/scripts/check-format-sources.mjs
// Needs Node 23.6+ (or 22.6+ with --experimental-strip-types) to import
// the .ts module directly.

import { test } from "node:test";
import assert from "node:assert/strict";
import { formatSourceLabels } from "../lib/formatSources.ts";

test("one provider repeated collapses to one label with a count", () => {
  assert.deepEqual(formatSourceLabels(["A", "A", "A", "A"]), ["A (4 sources)"]);
});

test("one source keeps its plain label", () => {
  assert.deepEqual(formatSourceLabels(["A"]), ["A"]);
});

test("mixed providers keep first-seen order and short counts", () => {
  assert.deepEqual(formatSourceLabels(["A", "B", "A"]), ["A (2)", "B"]);
  assert.deepEqual(formatSourceLabels(["Clinic A", "Clinic B", "Clinic A", "Clinic A"]), [
    "Clinic A (3)",
    "Clinic B",
  ]);
});

test("unlinked sources read as a plain phrase, singular or plural", () => {
  assert.deepEqual(formatSourceLabels([null, null]), ["2 sources without a linked file"]);
  assert.deepEqual(formatSourceLabels([null]), ["a source without a linked file"]);
  assert.deepEqual(formatSourceLabels(["A", null, "A"]), [
    "A (2)",
    "a source without a linked file",
  ]);
});

test("blank labels count as unlinked; labels are trimmed", () => {
  assert.deepEqual(formatSourceLabels(["", "  ", undefined]), [
    "3 sources without a linked file",
  ]);
  assert.deepEqual(formatSourceLabels(["A ", "A"]), ["A (2 sources)"]);
});

test("no sources gives no labels", () => {
  assert.deepEqual(formatSourceLabels([]), []);
});
