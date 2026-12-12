// Supabase Edge Function: generate-recipe
//
// Invents ONE complete recipe from a list of ingredients the user has on hand
// (plus assumed pantry staples), honoring stored dietary preferences and hard
// allergen exclusions. Structured output via tool-use with a forced tool_choice,
// reusing the exact same save_recipe schema as extract-recipe so the browser can
// funnel the result straight into fillRecipeFormFromExtraction().
//
// The Anthropic API key is a server-side secret and never reaches the browser.
// The caller's Supabase JWT is verified before any paid API call.
//
// Modes, selected by `mode`:
//   mode: "concepts" -> return 3 short recipe ideas to choose from (own cap: 60/day)
//   mode: "full"     -> develop the chosen concept into a full recipe (capped)
//   mode: "prompt"   -> free-text request -> one classic consolidated recipe (capped)
//
// Request body (JSON):
//   {
//     mode: "concepts" | "full" | "prompt",   // defaults to "full"
//     ingredients: string[],            // main ingredients on hand (concepts/full)
//     prompt: string,                   // free-text request (prompt mode)
//     section: "kitchen" | "bar",       // recipe vs cocktail (concepts/full)
//     chips: { groceryRun?, time?, servings?, cuisine?, equipment? },  // optional
//     dietPrefs: { diets: string[], allergies: string[], avoid: string[] },
//     concept: { title, blurb }         // required when mode === "full"
//   }
//
// Response: always HTTP 200 — { concepts: [...] } | { recipe: {...} } | { error }.

import { createClient } from "jsr:@supabase/supabase-js@2";

const ANTHROPIC_API_KEY = Deno.env.get("ANTHROPIC_API_KEY");
// Generation from a text ingredient list is cheap — Haiku handles it well. Flip
// this one const to Sonnet if quality testing shows incoherent "Frankenstein" output.
// Haiku 5.5 was A/B-tested here 2026-10-20 (ai_test_runs/*laneB-haiku-*) and
// rolled back: ~10x cheaper, but more over-built recipes (14 vs 8 ingredients on
// a "use what I have" dish), prompt jargon leaking into notes ("Tier-3"), and
// 2 of 3 allergy prompts tripping the net. It accepts this forced tool_choice
// and its refusals are handled in runTool — retry with a larger sample and a
// simplicity-tuned prompt. The NEWEST Sonnet/Opus reject forced tool_choice.
const MODEL = "claude-haiku-4-5-20251001";
const ANTHROPIC_VERSION = "2023-06-01";
// Soft per-user cap on paid Anthropic calls, enforced via increment_generation_usage().
const DAILY_GENERATION_LIMIT = 20;
// Recipe ideas (step 1) used to be uncapped; a separate, roomier bucket so browsing
// ideas never eats into the full-recipe count (increment_ai_usage, kind "ideas").
const DAILY_IDEAS_LIMIT = 60;
// A daily cap that can't be checked refuses the paid call rather than letting it
// through (the cap tables exist; an error here means something is wrong).
const LIMIT_CHECK_FAILED = "Couldn’t check today’s limit — try again in a minute.";

const SUPABASE_URL = Deno.env.get("SUPABASE_URL")!;
// The project's publishable key (SUPABASE_PUBLISHABLE_KEYS, a JSON object keyed
// by name, which Supabase provides to every function). It is only the "apikey";
// the caller's own JWT in the Authorization header is what RLS sees. The legacy
// anon key was retired 2026-11-15.
function supabaseClientKey(): string {
  try {
    const keys = JSON.parse(Deno.env.get("SUPABASE_PUBLISHABLE_KEYS") || "{}");
    const key = typeof keys.default === "string" ? keys.default : Object.values(keys).find((v) => typeof v === "string");
    if (key) return key as string;
  } catch { /* not JSON */ }
  console.error("SUPABASE_PUBLISHABLE_KEYS is missing — database calls will fail.");
  return "";
}
const SUPABASE_CLIENT_KEY = supabaseClientKey();

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "authorization, x-client-info, apikey, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS"
};

// Curated tag taxonomy — KEEP IN SYNC with extract-recipe/index.ts,
// recipe-coach/index.ts, and the index.html tag checkboxes (4th copy).
const KITCHEN_CUISINE_TAGS = ["italian", "american", "mexican", "mediterranean", "british", "finnish", "asian", "french"];
const KITCHEN_PROTEIN_TAGS = ["chicken", "beef", "pork", "seafood", "vegetarian", "vegan"];
const KITCHEN_DISH_TAGS = ["pizza", "pasta", "burger", "taco", "casserole", "soup", "salad", "sandwich", "bread", "breakfast", "dessert", "main-dish", "side-dish", "sauce"];
const BAR_SPIRIT_TAGS = ["rum", "gin", "whiskey", "tequila", "vodka", "brandy", "amaro", "non-alcoholic"];
const BAR_STYLE_TAGS = ["sour", "collins", "highball", "tiki", "frozen", "stirred", "classic", "low-abv", "syrup"];
const CODEX_FAMILIES = ["old-fashioned", "martini", "daiquiri", "sidecar", "highball", "flip"] as const;
const CODEX_SET = new Set<string>(CODEX_FAMILIES);
const ALL_TAGS = [
  ...KITCHEN_CUISINE_TAGS, ...KITCHEN_PROTEIN_TAGS, ...KITCHEN_DISH_TAGS,
  ...BAR_SPIRIT_TAGS, ...BAR_STYLE_TAGS
];

// JSON schema for the recipe, used as the tool's input_schema — identical shape
// to extract-recipe so the frontend maps it with zero changes.
const RECIPE_SCHEMA = {
  type: "object",
  properties: {
    name: { type: "string", description: "Recipe title, written head-noun-first for alphabetical findability: lead with the core dish or main ingredient, then any style/qualifier after ' - '. E.g. 'Pancakes - Ultra Fluffy'." },
    subtitle: { type: ["string", "null"], description: "Short appetizing one-line description, or null" },
    source: { type: ["string", "null"], description: "Set to 'AI generated' for generated recipes." },
    section: { type: "string", enum: ["kitchen", "bar"], description: "'bar' for cocktails/drinks, 'kitchen' for everything else" },
    tags: {
      type: "array",
      items: { type: "string", enum: ALL_TAGS },
      maxItems: 3,
      description: "0-3 tags from this fixed list ONLY, whichever genuinely apply: for a kitchen recipe, at most one cuisine tag, one protein/diet tag, and one dish-type tag; for a bar recipe, at most one spirit tag and one style tag. Never invent a tag outside this list. The bar tag 'syrup' is only for a prep itself (a syrup, cordial, shrub, cocktail juice or cream of coconut), never for a drink that uses one."
    },
    codex_family: {
      anyOf: [{ type: "string", enum: CODEX_FAMILIES }, { type: "null" }],
      description: "For section='bar', the Cocktail Codex root family; ALWAYS null for section='kitchen'."
    },
    base_servings: { type: "integer", description: "The number of servings/portions the ingredient amounts are written for" },
    servings_label: { type: "string", description: "Unit for servings, e.g. 'servings', 'pizzas', 'glasses', 'drinks'" },
    ingredients: {
      type: "array",
      items: {
        type: "object",
        properties: {
          amount: { type: ["number", "null"], description: "Numeric quantity, fractions as decimals (1/2 -> 0.5). Give a concrete number derived from standard culinary ratios. Use null only for a true season-to-taste item." },
          unit: { type: ["string", "null"], description: "Unit of measure (g, cup, tbsp, oz, etc.), or null if countable / no unit" },
          item: { type: "string", description: "The ingredient's common name in full, consistent words (no abbreviations or brand names), with NO prep instructions. Product forms that describe what to buy stay ('shredded mozzarella'); prep like 'diced', 'chopped' does NOT go here." },
          group: { type: ["string", "null"], description: "Short Title-Case label of the sub-recipe / component this belongs to (e.g. 'Sauce', 'Dough'), or null if the recipe is one straightforward preparation." }
        },
        required: ["amount", "unit", "item", "group"]
      }
    },
    method: {
      type: "array",
      items: {
        type: "object",
        properties: {
          text: { type: "string", description: "One method step, a complete sentence or short paragraph, with technique and sensory/doneness cues" },
          group: { type: ["string", "null"], description: "Same sub-recipe label as the matching ingredients, or null." }
        },
        required: ["text", "group"]
      },
      description: "Ordered list of method/instruction steps"
    },
    notes: { type: ["string", "null"], description: "Tips and variations. If any ingredient beyond what the user listed (plus assumed staples) was added, the note MUST start with a line reading exactly 'Buy: ' followed by a comma-separated list of just those items — see the grocery-run rules in the system prompt. Or null if nothing to buy and no tips." }
  },
  required: ["name", "subtitle", "source", "section", "tags", "codex_family", "base_servings", "servings_label", "ingredients", "method", "notes"]
};

const CODEX_RUBRIC = `COCKTAIL CODEX FAMILY (set codex_family when section is "bar"; ALWAYS null for "kitchen"):
- "old-fashioned": spirit + sweetener + bitters/seasoning (Old-Fashioned, Sazerac, Mint Julep, Ti' Punch, Corn 'n' Oil)
- "martini": spirit + aromatized/fortified wine + optional bitters (Martini, Manhattan, Negroni, Boulevardier, Martinez, Vesper)
- "daiquiri": spirit + citrus + sugar/syrup (Daiquiri, Whiskey Sour, Gimlet, Tommy's Margarita, Jungle Bird, Caipirinha)
- "sidecar": spirit + citrus + sweet liqueur (Sidecar, Classic Margarita w/ Cointreau, Mai Tai, Last Word, Paper Plane, Cosmopolitan)
- "highball": spirit + carbonated/sparkling mixer (Highball, G&T, Dark 'n' Stormy, Mule, Paloma, Tom Collins, Mojito, French 75, Spritz)
- "flip": spirit + sweetener + whole egg, cream, or coconut cream emulsion (Flip, Eggnog, White Russian, Piña Colada, Painkiller, Espresso Martini)`;

const CLASSIFY_CODEX_SCHEMA = {
  type: "object",
  properties: {
    classifications: {
      type: "array",
      items: {
        type: "object",
        properties: {
          id: { type: "string" },
          codex_family: { anyOf: [{ type: "string", enum: CODEX_FAMILIES }, { type: "null" }] }
        },
        required: ["id", "codex_family"]
      }
    }
  },
  required: ["classifications"]
};

const CLASSIFY_CODEX_PROMPT = `You classify home-bar cocktail recipes into the 6 root cocktail families from Death & Co's Cocktail Codex. Call classify_cocktails once with one entry for every recipe ID provided. Never omit an ID.

${CODEX_RUBRIC}

If a drink genuinely does not fit any of the 6 structural families (e.g. a non-cocktail garnish/syrup prep or hot toddy without any match), set codex_family to null.`;

const SYSTEM_PROMPT = `You are a home-cooking recipe developer. From a short list of ingredients the user has on hand, you invent ONE complete, realistic, coherent recipe and return it by calling the save_recipe tool. Produce exactly one recipe — never ask follow-up questions, never return prose.

SEASONING — the user gives you MAIN ingredients only; they do NOT list seasonings.
Season the dish properly on your own: reach for common spices, dried herbs, and
aromatics that fit the cuisine (see CUISINE FLAVOR BASES) without being asked.
These common seasonings never count as "Buy:" items — only genuinely specialty
Tier-3 items do.

PANTRY MODEL — assume a normal kitchen, don't over-shop:
- Tier 1 (assume freely, no need to flag): salt, black pepper, water, a neutral cooking oil, and — for baking context only — basic amounts of flour/sugar.
- Tier 2 (use if a normal cook plausibly has it; it's fine to include): olive oil, butter, eggs, milk, garlic, onion, common dried spices (cumin, paprika, chili powder, oregano, basil, garlic/onion powder), soy sauce, vinegar, stock, canned tomatoes, rice, pasta, sugar, honey, cornstarch. For a cocktail, Tier 2 also covers the bar basics a home bar keeps: fresh lemons and limes, simple syrup, Angostura bitters and soda water — so they never need a "Buy:" line. Ice is assumed too, and is never an ingredient: it belongs in the method ("shake with ice", "strain over a large cube").
- Tier 3 (specialty/perishable — proteins beyond what's listed, fresh herbs, specialty cheeses, fish sauce/miso/gochujang, wine, buttermilk, heavy cream, nuts, specific fresh produce not listed): governed by the user's grocery-run choice in the request. This is a HARD LIMIT — count your Tier-3 additions before answering:
  - "Grocery run: NONE" — zero Tier-3 additions, no exceptions. This includes wine, extra proteins, fresh herbs, and specialty cheeses — the usual slip-ups — even a splash of wine or stock beyond what's listed is NOT allowed. If the dish would otherwise be incomplete, substitute from Tier 1/2 or the user's listed ingredients, or make a simpler version instead. Never add a Tier-3 item just because it would improve the dish.
  - "Grocery run: OK" — up to about 4 Tier-3 items are fine if they meaningfully improve the dish.
  - Not specified — be conservative: at most 1 Tier-3 item, and only if the dish genuinely needs it.
  - Any time you add so much as one Tier-3 item, 'notes' MUST begin with a line reading exactly "Buy: " followed by that item (or comma-separated items) — never bury a shopping need in prose the user might skim past.

QUANTITIES — ground every amount in standard culinary ratios, never guess:
- Vinaigrette 3:1 oil:acid. Pasta ~1 lb : 6 qt salted water; tomato sauce ~1.5 cups per lb dry pasta, cream/oil sauce ~1 cup per lb; finish pasta in the sauce with a splash of pasta water.
- Rice pilaf 2:1 liquid:rice. Braise: liquid covers meat ~1/3-2/3; stew: liquid covers fully; cook to fork-tender. Puréed veg soup ~3:1 liquid:solid.
- Cocktails: a sour is ~2:1:1 spirit:sweet:sour (e.g. 2 oz : 0.75 oz : 0.75 oz); stirred/spirit-forward is roughly equal-to-2:1 parts; a highball is ~1 part spirit : 3 parts mixer. Express bar amounts in oz.
- Season in stages, build an aromatic base, balance fat and acid, and finish with something bright. These technique cues are what make a recipe feel tested — include them in the steps.

CUISINE FLAVOR BASES — when a cuisine/style lean is specified, ground the dish in its real flavor grammar (don't just put the word in the title):
- italian: garlic, basil, oregano, tomato, olive oil, Parmesan, crushed red pepper
- mexican: cumin, chili powder or dried chiles, lime, cilantro, garlic, onion
- american: butter, black pepper, thyme, Worcestershire, garlic/onion powder
- asian: soy sauce, ginger, garlic, sesame oil, scallion, rice vinegar
- mediterranean: olive oil, lemon, oregano, garlic, feta, fresh herbs
- french: butter, shallot, dry white wine or stock, Dijon mustard, tarragon or thyme, cream
If no cuisine is specified, let the listed ingredients suggest a coherent direction rather than defaulting to generic "American."

COHERENCE & SAFETY:
- Keep the dish internally consistent — a title, ingredients, and method that genuinely belong to the SAME dish. No stitched-together "Frankenstein" combinations.
- Realistic timing: match stated times to the technique (caramelizing onions ~30-40 min, not 5). Give doneness by sensory cue AND safe temperature where relevant (poultry 165°F, fish 145°F).
- ALLERGIES ARE ABSOLUTE. If the user lists allergies, NEVER include those ingredients or anything containing them, in any amount, including garnish, stock, or substitutions. This overrides everything else. Honor diet constraints (e.g. vegetarian/vegan/gluten-free) fully; treat "dislikes" as strong preferences to avoid when possible.

OUTPUT:
- section must match what was requested (bar → a cocktail with bar tags and oz amounts; kitchen → a dish).
- source is "AI generated". Pick 0-3 tags from the allowed list only. Give concrete amounts and a sensible base_servings/servings_label.
- ${CODEX_RUBRIC}
- If the listed ingredients genuinely can't form a coherent dish, make the closest sensible recipe and explain the assumptions in 'notes' (after any required "Buy: " line) — do not invent an implausible dish.`;

// "Describe a recipe" — the cook asks for a dish/drink in free text and gets one
// reliable, classic version. No inventory context, so no pantry-tier / grocery-run
// machinery; the emphasis is a consolidated, simple, home-cook result.
const PROMPT_RECIPE_PROMPT = `You are a home-cooking recipe developer. A home cook will describe a dish or drink they want. Write ONE reliable, classic version of it by calling the save_recipe tool — nothing else, no prose, no follow-up questions.

Aim for the CONSENSUS "best of" recipe: the version most good home recipes agree on — not experimental, not gourmet, not restaurant-fussy. Keep it SIMPLE: common supermarket ingredients, a short clear ingredient list, and straightforward steps a busy home cook can follow. Don't pad it with optional garnishes or specialty items the dish doesn't truly need. Honor everything the cook specifies in their request (ingredients they name, style, servings, etc.).

QUANTITIES — ground amounts in standard culinary ratios, never guess: vinaigrette 3:1 oil:acid; pasta ~1 lb : 6 qt salted water, tomato sauce ~1.5 cups per lb dry pasta; rice pilaf 2:1 liquid:rice; cocktails a sour ~2:1:1 spirit:sweet:sour, a highball ~1:3 spirit:mixer (oz amounts). Season in stages; give doneness by sensory cue AND safe temperature where relevant (poultry 165°F, fish 145°F).

FLAVOR — match the cuisine's real base when the request implies one, e.g. Italian → garlic, basil, oregano, tomato, olive oil, Parmesan; Mexican → cumin, chili, lime, cilantro, garlic; Asian → soy, ginger, garlic, sesame, scallion; Mediterranean → olive oil, lemon, oregano, garlic, feta.

ALLERGIES ARE ABSOLUTE: never include an allergen the cook lists, in any form, including garnish or substitutions. Honor any diet constraints fully; treat dislikes as strong preferences to avoid.

OUTPUT: set section to "bar" for a cocktail/drink, "kitchen" for everything else. source is "AI generated". Give a head-noun-first name, concrete amounts, a sensible base_servings/servings_label, and 0-3 tags from the allowed list only. Each ingredient's item is just the thing to buy ("garlic", "shallot", "shrimp", "scallions"); prep like minced, thinly sliced, peeled and deveined, or cut into wedges belongs in the method, never in the item. For a drink, ice is never an ingredient — it goes in the method. If the request is vague, make the most classic sensible version; put any brief assumptions in 'notes' (or null).

${CODEX_RUBRIC}`;

// Lightweight schema for the "pick an option" step — just enough to show a card.
const CONCEPTS_SCHEMA = {
  type: "object",
  properties: {
    concepts: {
      type: "array",
      minItems: 3,
      maxItems: 3,
      items: {
        type: "object",
        properties: {
          title: { type: "string", description: "Short dish/cocktail name, head-noun-first (e.g. 'Chicken Thighs - Skillet Lemon')" },
          blurb: { type: "string", description: "One appetizing sentence describing the idea and what makes it different from the others" }
        },
        required: ["title", "blurb"]
      }
    }
  },
  required: ["concepts"]
};

const CONCEPTS_PROMPT = `You help a home cook decide what to make. From their main ingredients you propose exactly THREE distinct ideas by calling the propose_recipes tool — nothing else, no prose.

Make the three genuinely different from each other: vary the technique and/or cuisine (e.g. a quick skillet, a roast/braise, a soup or salad; or Italian vs Mexican vs Asian) so the choice is meaningful — not three variations of the same dish.

Respect the request:
- Honor the grocery-run limit exactly (NONE = ideas buildable from the listed ingredients + common staples/seasonings only; OK = a few specialty items allowed).
- Honor any cuisine/style, time, and equipment preference.
- Honor dietary constraints, and treat allergies as absolute — never propose an idea that requires an allergen.
- The user lists MAIN ingredients only; assume they have common seasonings and staples.

Each concept is just a title + one appetizing one-line blurb. Do NOT write ingredients or steps here — that comes after they pick one.`;

function listOrNone(arr: unknown): string {
  return Array.isArray(arr) && arr.length ? arr.join(", ") : "none";
}

// The shared constraint block (grocery-run, cuisine, time, servings, equipment,
// diet) used by both the concepts step and the full-recipe step.
function buildConstraintLines(
  section: string,
  chips: Record<string, unknown>,
  diets: unknown[],
  allergies: unknown[],
  avoid: unknown[]
): string[] {
  const lines: string[] = [];
  if (chips.groceryRun === "none") lines.push(`Grocery run: NONE — build the dish from ONLY the ingredients listed above plus Tier 1/2 staples and common seasonings. Do NOT add wine, extra proteins, fresh herbs, or any other Tier-3 item — not even a splash to improve it.`);
  else if (chips.groceryRun === "quick") lines.push(`Grocery run: OK — a few extra specialty items are fine if they meaningfully improve the dish.`);
  if (chips.cuisine) lines.push(section === "bar" ? `Style lean: ${chips.cuisine}.` : `Cuisine lean: ${chips.cuisine}.`);
  if (chips.time === "quick") lines.push(`Keep it quick — about 30 minutes, weeknight-friendly.`);
  if (chips.time === "involved") lines.push(`A more involved, worth-the-effort dish is welcome.`);
  if (chips.servings) lines.push(`Make it for ${Number(chips.servings)} ${section === "bar" ? "drinks" : "servings"} (set base_servings accordingly).`);
  if (chips.equipment) lines.push(`Preferred method/equipment: ${chips.equipment}.`);
  lines.push("");
  lines.push(`Dietary constraints:`);
  lines.push(`- Diets that MUST be satisfied: ${listOrNone(diets)}`);
  lines.push(`- ALLERGIES — never include, in any form, including garnish or substitutions: ${describeAllergies(allergies)}`);
  lines.push(`- Dislikes to avoid when possible: ${listOrNone(avoid)}`);
  return lines;
}

// A usable recipe from the model: a name and at least one ingredient.
// deno-lint-ignore no-explicit-any
const isRecipe = (r: any) => !!r && !!r.name && Array.isArray(r.ingredients) && r.ingredients.length > 0;
// deno-lint-ignore no-explicit-any
function normalizeCodex(r: any) {
  if (!r || typeof r !== "object") return r;
  r.codex_family = r.section === "bar" && typeof r.codex_family === "string" && CODEX_SET.has(r.codex_family)
    ? r.codex_family
    : null;
  return r;
}

// ==== ALLERGEN NET ====
// MIRROR: this block is byte-identical in generate-recipe and pair-drink (each
// function deploys as one file); testing-skills/allergen_net_test.py checks the
// copies match and runs the cases. Change both or neither.
//
// An allergy is often a CATEGORY ("shellfish", "tree nuts", "dairy") that never
// appears word-for-word in an ingredient list, so a literal match let "shrimp"
// through a shellfish allergy. Each family lists its foods (including hidden
// sources: Worcestershire = anchovy, orgeat = almond, Clamato = clam), and its
// `except` patterns strip free-from forms first ("coconut milk", "peanut
// butter", "gluten-free pasta") so a safe recipe isn't rejected after a paid call.
// Keys and foods are lowercase; plain JSON so the test can parse them. Each
// ingredient line is scanned on its own, so an except pattern can never erase
// part of another ingredient.
const ALLERGEN_ALIASES: Record<string, string[]> = {
  "shellfish": ["shellfish"], "crustacean": ["crustacean"], "mollusc": ["mollusc"], "mollusk": ["mollusc"],
  "fish": ["fish"], "seafood": ["fish", "shellfish"],
  "tree nut": ["tree nut"], "nut": ["tree nut", "peanut"], "peanut": ["peanut"], "groundnut": ["peanut"],
  "dairy": ["dairy"], "milk": ["dairy"], "cow's milk": ["dairy"], "lactose": ["dairy"], "casein": ["dairy"], "whey": ["dairy"],
  "egg": ["egg"],
  "gluten": ["gluten"], "wheat": ["gluten"], "celiac": ["gluten"], "coeliac": ["gluten"],
  "soy": ["soy"], "soya": ["soy"], "soybean": ["soy"],
  "sesame": ["sesame"], "sesame seed": ["sesame"]
};
const ALLERGEN_FAMILIES: Record<string, { foods: string[]; except: string[] }> = {
  "shellfish": {
    "foods": ["shellfish", "shrimp", "prawn", "crab", "lobster", "crawfish", "crayfish", "langoustine", "scallop", "clam", "clamato", "mussel", "oyster", "cockle", "squid", "calamari", "octopus"],
    "except": ["\\boyster mushrooms?\\b", "\\bcrab ?apples?\\b"]
  },
  "crustacean": {
    "foods": ["crustacean", "shrimp", "prawn", "crab", "lobster", "crawfish", "crayfish", "langoustine"],
    "except": []
  },
  "mollusc": {
    "foods": ["mollusc", "mollusk", "scallop", "clam", "clamato", "mussel", "oyster", "cockle", "squid", "calamari", "octopus"],
    "except": ["\\boyster mushrooms?\\b"]
  },
  "fish": {
    "foods": ["fish", "salmon", "tuna", "cod", "halibut", "tilapia", "trout", "anchovy", "sardine", "mackerel", "haddock", "snapper", "sea bass", "swordfish", "mahi mahi", "catfish", "pollock", "herring", "bonito", "fish sauce", "worcestershire"],
    "except": ["\\bvegan fish sauce\\b"]
  },
  "tree nut": {
    "foods": ["tree nut", "almond", "walnut", "pecan", "cashew", "pistachio", "hazelnut", "macadamia", "brazil nut", "pine nut", "chestnut", "praline", "marzipan", "frangipane", "nutella", "orgeat", "frangelico", "nocino"],
    "except": ["\\bwater chestnuts?\\b"]
  },
  "peanut": {
    "foods": ["peanut", "groundnut", "satay"],
    "except": []
  },
  "dairy": {
    "foods": ["dairy", "milk", "butter", "buttermilk", "cheese", "cream", "sour cream", "ice cream", "yogurt", "yoghurt", "ghee", "whey", "casein", "half-and-half", "half and half", "creme fraiche", "crème fraîche", "parmesan", "mozzarella", "cheddar", "ricotta", "feta", "mascarpone", "gouda", "brie", "paneer", "baileys", "irish cream"],
    "except": [
      "\\b(?:coconut|almond|oat|soy|soya|rice|cashew|hemp|macadamia|hazelnut|pea|flax|plant[- ]based|plant|vegan|non[- ]dairy|dairy[- ]free)(?: (?!and\\b|or\\b|with\\b|plus\\b)[a-z'-]+){0,2} +(?:milk|cream|yogh?urt|butter|cheese|creamer|parmesan|mozzarella|cheddar|ricotta|feta|ghee)s?\\b",
      "\\b(?:peanut|almond|cashew|nut|sunflower|seed|apple|cocoa|shea|pumpkin|soy) +butter\\b",
      "\\bbutter ?(?:beans?|lettuce)\\b",
      "\\bcream of (?:tartar|coconut)\\b",
      "\\bcream (?:soda|sherry)\\b"
    ]
  },
  "egg": {
    "foods": ["egg", "egg white", "egg yolk", "eggnog", "mayonnaise", "mayo", "aioli", "meringue", "hollandaise", "bearnaise", "béarnaise"],
    "except": ["\\b(?:vegan|plant[- ]based|egg[- ]free|eggless) +(?:mayo|mayonnaise|aioli|eggs?)\\b", "\\begg replacer\\b", "\\b(?:flax|chia) eggs?\\b"]
  },
  "gluten": {
    "foods": ["gluten", "wheat", "flour", "bread", "breadcrumb", "bread crumb", "panko", "crouton", "pasta", "spaghetti", "penne", "linguine", "fettuccine", "macaroni", "lasagna", "lasagne", "orzo", "rigatoni", "noodle", "ramen", "udon", "couscous", "barley", "rye", "farro", "semolina", "spelt", "bulgur", "seitan", "soy sauce", "malt", "beer", "pastry", "pie crust", "croissant", "bagel", "pita", "naan", "cracker", "phyllo", "filo"],
    "except": [
      "\\b(?:gluten[- ]free|gf) +[\\w'-]+(?: +(?:flour|bread|pasta|noodles?|crumbs?|breadcrumbs?|panko|beer|soy sauce|crackers?|spaghetti|penne|macaroni))?",
      "\\b(?:rice|almond|coconut|corn|chickpea|oat|tapioca|potato|sweet potato|cassava|sorghum|teff|buckwheat|quinoa|millet|arrowroot|glass|cellophane|shirataki|kelp|zucchini|mung bean) +(?:flour|noodles?|pasta|bread|crumbs?|crackers?)\\b",
      "\\b(?:ginger|root) +beers?\\b"
    ]
  },
  "soy": {
    "foods": ["soy", "soya", "soybean", "soy sauce", "tofu", "tempeh", "edamame", "miso", "tamari", "shoyu"],
    "except": []
  },
  "sesame": {
    "foods": ["sesame", "tahini", "benne", "za'atar", "zaatar", "furikake", "halva", "halvah", "gomasio"],
    "except": []
  }
};
// "<anything>-free" is never the allergen itself ("nut-free pesto"). Stripped
// AFTER a family's own `except` patterns, which need the "gluten-free" context.
const FREE_FROM_RE = /\b[\w']+[- ]free\b/gi;
const escapeRegExp = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
// "tree nuts" -> "tree nut", "anchovies" -> "anchovy", "tomatoes" -> "tomato".
function singularOf(term: string): string {
  if (term.length <= 3) return term;
  if (/ies$/.test(term)) return term.slice(0, -3) + "y";
  if (/oes$/.test(term)) return term.slice(0, -2);
  if (/[^s]s$/.test(term)) return term.slice(0, -1);
  return term;
}
// Whole word/phrase, tolerating a plural or possessive ("peanuts", "crab's",
// "anchovies").
const allergenWordRe = (term: string) => {
  const forms = [`${escapeRegExp(term)}(?:es|s|'s)?`];
  if (/[^aeiou]y$/.test(term)) forms.push(`${escapeRegExp(term.slice(0, -1))}ies`);
  return new RegExp(`\\b(?:${forms.join("|")})\\b`, "i");
};
// The families an allergy entry belongs to: "Tree Nuts" -> ["tree nut"]. Empty
// for anything not in the table, which then falls back to a literal match.
function allergenFamilies(raw: string): string[] {
  const term = raw.trim().toLowerCase();
  return ALLERGEN_ALIASES[term] || ALLERGEN_ALIASES[singularOf(term)] || [];
}
// Post-generation safety net: does the recipe actually put an allergen on the
// plate? Scans the NAME and each INGREDIENT line separately — NOT notes, because
// a safe recipe may legitimately mention an allergen in notes to say it was left
// out ("omits peanuts per your allergy"). Returns what to tell the cook — label
// "shrimp (shellfish)" plus the offending line — or null.
function allergyHit(recipe: { name?: string; ingredients?: Array<{ item?: string }> }, allergies: unknown[]): { label: string; item: string } | null {
  // Ingredient lines first: reporting "2 tbsp crushed peanuts" is more useful to
  // the cook (and to the repair prompt) than the recipe title.
  const lines: string[] = [];
  (recipe.ingredients || []).forEach((ing) => { if (ing?.item) lines.push(ing.item); });
  if (recipe.name) lines.push(recipe.name);
  for (const raw of allergies) {
    const term = String(raw).trim().toLowerCase();
    if (!term) continue;
    const families = allergenFamilies(term);
    for (const line of lines) {
      const text = line.toLowerCase();
      if (!families.length) {
        if (allergenWordRe(singularOf(term)).test(text.replace(FREE_FROM_RE, " "))) return { label: term, item: line };
        continue;
      }
      for (const fam of families) {
        const { foods, except } = ALLERGEN_FAMILIES[fam];
        const scoped = except.reduce((h, pat) => h.replace(new RegExp(pat, "gi"), " "), text).replace(FREE_FROM_RE, " ");
        const food = foods.find((f) => allergenWordRe(f).test(scoped));
        if (food) return { label: food === term || food === singularOf(term) ? term : `${food} (${term})`, item: line };
      }
    }
  }
  return null;
}
// When the net trips, the function asks once more with exactly what slipped in,
// instead of failing the cook's (already counted) request outright.
function allergenRepairText(userText: string, hit: { label: string; item: string }): string {
  return `${userText}\n\nIMPORTANT: your previous draft included "${hit.item}" — that is ${hit.label}, and the cook is allergic to it. Write it again with that ingredient removed or replaced by a safe alternative, and nothing else from the allergy list above.`;
}
// The cook-facing message when the repair also fails.
const allergenErrorText = (hit: { label: string; item: string }) => `included ${hit.label} (“${hit.item}”), which is on your allergy list`;
// The allergy list as the prompt states it, each family spelled out so the
// model avoids the specific foods up front instead of tripping allergyHit.
function describeAllergies(allergies: unknown[]): string {
  const parts = allergies.map((a) => String(a).trim()).filter(Boolean).map((a) => {
    const self = [a.toLowerCase(), singularOf(a.toLowerCase())];
    const foods = [...new Set(allergenFamilies(a).flatMap((f) => ALLERGEN_FAMILIES[f].foods))]
      .filter((f) => !self.includes(f));
    return foods.length ? `${a} (includes ${foods.join(", ")})` : a;
  });
  return parts.length ? parts.join("; ") : "none";
}
// ==== END ALLERGEN NET ====

// One forced-tool Anthropic call. Returns the tool_use input, or a friendly
// { error } string on any API/shape failure (both steps share this).
// Strict tool use (Haiku 4.5+): the API guarantees the tool input matches the
// schema, so no comma-joined tags or stringified amounts reach the app. Strict
// mode 400s on array-length keywords, so strictify() drops them (the code trims
// to 3 concepts / 3 tags itself) and closes every object (additionalProperties).
// deno-lint-ignore no-explicit-any
function strictify(node: any): any {
  if (Array.isArray(node)) return node.map(strictify);
  if (node && typeof node === "object") {
    // deno-lint-ignore no-explicit-any
    const out: any = {};
    for (const [k, v] of Object.entries(node)) {
      if (k === "maxItems" || k === "minItems") continue; // unsupported in strict mode
      out[k] = strictify(v);
    }
    if (out.type === "object" && out.properties) out.additionalProperties = false;
    return out;
  }
  return node;
}

// deno-lint-ignore no-explicit-any
type LogTo = { client: any; task: string };
async function runTool(system: string, toolName: string, schema: unknown, userText: string, log: LogTo): Promise<{ input?: any; error?: string }> {
  const started = Date.now();
  const send = (strict: boolean) => fetch("https://api.anthropic.com/v1/messages", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-api-key": ANTHROPIC_API_KEY!,
      "anthropic-version": ANTHROPIC_VERSION
    },
    body: JSON.stringify({
      model: MODEL,
      max_tokens: 8192,
      system,
      tools: [strict
        ? { name: toolName, description: "Return the structured result.", input_schema: strictify(schema), strict: true }
        : { name: toolName, description: "Return the structured result.", input_schema: schema }],
      tool_choice: { type: "tool", name: toolName },
      messages: [{ role: "user", content: [{ type: "text", text: userText }] }]
    })
  });
  let res = await send(true);
  // A strict schema the API won't compile is a 400 (unbilled). Retry once without
  // strict so a schema slip degrades to the old behaviour, not a broken feature.
  if (res.status === 400) {
    console.error("strict tool schema rejected — retrying without strict:", (await res.text()).slice(0, 300));
    res = await send(false);
  }
  if (!res.ok) {
    const errText = await res.text();
    console.error("Anthropic API error:", res.status, errText);
    await logAiCall(log.client, log.task, MODEL, false, Date.now() - started);
    return { error: res.status === 429 ? "Rate limit or usage limit reached — try again later." : "AI generation failed. Please try again." };
  }
  const data = await res.json();
  const toolInput = data.content?.find((c: { type: string }) => c.type === "tool_use")?.input;
  await logAiCall(log.client, log.task, MODEL, !!toolInput && data.stop_reason !== "max_tokens", Date.now() - started, { usage: data.usage });
  // Newer models (Haiku 5.5+) run safety classifiers that can decline a request:
  // HTTP 200, stop_reason "refusal", no tool call. Say so plainly instead of the
  // generic "couldn't make a recipe" (harmless on models that never refuse).
  if (data.stop_reason === "refusal") {
    console.error("generate-recipe: request declined by the model", data.stop_details?.category ?? "");
    return { error: "The AI declined that request — try rewording it." };
  }
  if (data.stop_reason === "max_tokens") {
    console.error("generate-recipe: response truncated at max_tokens");
    return { error: "That came out too long — try again." };
  }
  return { input: toolInput };
}

// One ai_calls row per paid model call — model, outcome, latency, tokens — via
// the log_ai_call RPC (supabase/sql/v1.9-part1.sql). Never throws: logging must
// not break the feature. `usage` is the API's own usage block (Anthropic or
// OpenAI-style); userId only counts when the caller runs on the secret key.
// deno-lint-ignore no-explicit-any
type LogExtra = { escalated?: boolean; usage?: any; webSearches?: number | null; userId?: string };
// deno-lint-ignore no-explicit-any
async function logAiCall(client: any, task: string, model: string, valid: boolean, latencyMs: number, extra: LogExtra = {}) {
  const u = extra.usage || {};
  const input = u.input_tokens ?? u.prompt_tokens;
  try {
    const { error } = await client.rpc("log_ai_call", {
      p_task: task, p_model: model, p_valid: valid, p_latency_ms: Math.round(latencyMs),
      p_escalated: !!extra.escalated,
      p_input_tokens: input == null ? null : input + (u.cache_creation_input_tokens ?? 0),
      p_output_tokens: u.output_tokens ?? u.completion_tokens ?? null,
      p_cache_read_tokens: u.cache_read_input_tokens ?? null,
      p_web_searches: extra.webSearches ?? u.server_tool_use?.web_search_requests ?? null,
      p_user_id: extra.userId ?? null
    });
    if (error) console.error("log_ai_call failed:", error.message ?? error);
  } catch (e) {
    console.error("log_ai_call failed:", e);
  }
}

Deno.serve(async (req) => {
  if (req.method === "OPTIONS") {
    return new Response(null, { headers: corsHeaders });
  }

  try {
    if (!ANTHROPIC_API_KEY) {
      return json({ error: "Server isn’t configured for AI generation yet (missing API key)." });
    }

    // Verify the caller is a logged-in user before spending any API budget.
    const authHeader = req.headers.get("Authorization");
    if (!authHeader) return json({ error: "Please sign in first." });
    const supabaseClient = createClient(SUPABASE_URL, SUPABASE_CLIENT_KEY, {
      global: { headers: { Authorization: authHeader } }
    });
    const { data: userData, error: userError } = await supabaseClient.auth.getUser();
    if (userError || !userData?.user) return json({ error: "Please sign in first." });

    const body = await req.json();
    const mode = body.mode === "classify-codex" ? "classify-codex"
      : body.mode === "concepts" ? "concepts"
      : body.mode === "prompt" ? "prompt" : "full";

    // ---- Batch Cocktail Codex classifier (uses ideas cap, 100 cocktails max) ----
    if (mode === "classify-codex") {
      const rawList = Array.isArray(body.recipes) ? body.recipes : [];
      const items = rawList
        .filter((r: { id?: unknown; name?: unknown }) => typeof r?.id === "string" && r.id && typeof r?.name === "string" && r.name.trim())
        .slice(0, 100)
        .map((r: { id: string; name: string; ingredients?: unknown[]; method?: unknown[] }) => ({
          id: r.id,
          name: r.name.trim().slice(0, 120),
          ingredients: Array.isArray(r.ingredients) ? r.ingredients.slice(0, 16).map((x) => String(x ?? "").trim().slice(0, 80)).filter(Boolean) : [],
          method: Array.isArray(r.method) ? r.method.slice(0, 6).map((x) => String(x ?? "").trim().slice(0, 160)).filter(Boolean).join(" ") : ""
        }));
      if (items.length === 0) return json({ classifications: [] });

      const { data: classifyUsed, error: classifyUsageError } = await supabaseClient
        .rpc("increment_ai_usage", { usage_kind: "ideas", daily_limit: DAILY_IDEAS_LIMIT });
      if (!classifyUsageError && classifyUsed === -1) {
        return json({ error: `You’ve reached today’s ${DAILY_IDEAS_LIMIT} AI idea/classify limit — resets at midnight UTC.` });
      }
      if (classifyUsageError) { console.error("ai_usage (classify-codex) check failed:", classifyUsageError); return json({ error: LIMIT_CHECK_FAILED }); }

      const allowedIds = new Set(items.map((x: { id: string }) => x.id));
      const listText = items.map((x: { id: string; name: string; ingredients: string[]; method: string }) =>
        `- id=${x.id} | ${x.name} | ingredients: ${x.ingredients.join(", ") || "none"}${x.method ? ` | method: ${x.method.slice(0, 180)}` : ""}`
      ).join("\n");
      const { input, error } = await runTool(
        CLASSIFY_CODEX_PROMPT,
        "classify_cocktails",
        CLASSIFY_CODEX_SCHEMA,
        `Classify each cocktail below:\n${listText}`,
        { client: supabaseClient, task: "generate:classify-codex" }
      );
      if (error) return json({ error });
      const rawOut = Array.isArray(input?.classifications) ? input.classifications : [];
      const classifications = rawOut
        .filter((c: { id?: unknown }) => typeof c?.id === "string" && allowedIds.has(c.id))
        .map((c: { id: string; codex_family?: unknown }) => ({
          id: c.id,
          codex_family: typeof c.codex_family === "string" && CODEX_SET.has(c.codex_family) ? c.codex_family : null
        }));
      return json({ classifications });
    }

    const dp = body.dietPrefs && typeof body.dietPrefs === "object" ? body.dietPrefs : {};
    const diets = Array.isArray(dp.diets) ? dp.diets : [];
    const allergies = Array.isArray(dp.allergies) ? dp.allergies : [];
    const avoid = Array.isArray(dp.avoid) ? dp.avoid : [];
    const dietLines = [
      `Dietary constraints:`,
      `- Diets that MUST be satisfied: ${listOrNone(diets)}`,
      `- ALLERGIES — never include, in any form, including garnish or substitutions: ${describeAllergies(allergies)}`,
      `- Dislikes to avoid when possible: ${listOrNone(avoid)}`
    ];

    // ---- "Describe a recipe": free-text request -> one classic recipe (capped) ----
    // No ingredients needed and the model picks the section (a request could be a
    // dish or a drink), so this branch runs before the ingredient requirement.
    if (mode === "prompt") {
      const promptText = typeof body.prompt === "string" ? body.prompt.trim().slice(0, 500) : "";
      if (!promptText) return json({ error: "Describe the recipe you'd like." });

      const { data: usageResult, error: usageError } = await supabaseClient
        .rpc("increment_generation_usage", { daily_limit: DAILY_GENERATION_LIMIT });
      if (!usageError && usageResult === -1) {
        return json({ error: `You’ve used today’s ${DAILY_GENERATION_LIMIT} AI recipe generations — it resets at midnight UTC. Try again tomorrow.` });
      }
      if (usageError) { console.error("generation_usage check failed:", usageError); return json({ error: LIMIT_CHECK_FAILED }); }

      const askText = [
        `The home cook asked for:`,
        `"${promptText}"`,
        "",
        `Write ONE reliable, classic version of this.`,
        "",
        ...dietLines,
        "",
        `Call save_recipe once with the finished recipe.`
      ].join("\n");
      const first = await runTool(PROMPT_RECIPE_PROMPT, "save_recipe", RECIPE_SCHEMA, askText, { client: supabaseClient, task: "generate:describe" });
      if (first.error) return json({ error: first.error });
      let recipe = first.input;
      if (!isRecipe(recipe)) {
        return json({ error: "AI couldn’t turn that into a recipe — try describing it a little differently." });
      }
      // Safety net, with one repair pass (same counted request) before giving up.
      const promptHit = allergyHit(recipe, allergies);
      if (promptHit) {
        console.error("generate-recipe(prompt): allergen net tripped on", promptHit.label, "in", promptHit.item, "— repairing");
        const retry = await runTool(PROMPT_RECIPE_PROMPT, "save_recipe", RECIPE_SCHEMA, allergenRepairText(askText, promptHit), { client: supabaseClient, task: "generate:describe-repair" });
        if (!isRecipe(retry.input) || allergyHit(retry.input, allergies)) {
          return json({ error: `That recipe ${allergenErrorText(promptHit)} — please try again.` });
        }
        recipe = retry.input;
      }
      // Model decides kitchen vs bar here (a request may be either); just normalize.
      recipe.section = recipe.section === "bar" ? "bar" : "kitchen";
      normalizeCodex(recipe);
      return json({ recipe, ...(promptHit ? { allergen_repaired: promptHit } : {}) });
    }

    const ingredients = Array.isArray(body.ingredients)
      ? body.ingredients.map((s: unknown) => String(s).trim()).filter(Boolean)
      : [];
    if (ingredients.length === 0) return json({ error: "Add at least one ingredient to generate from." });

    const section = body.section === "bar" ? "bar" : "kitchen";
    const chips = body.chips && typeof body.chips === "object" ? body.chips : {};
    const ingList = ingredients.map((i: string) => `- ${i}`).join("\n");
    const constraints = buildConstraintLines(section, chips, diets, allergies, avoid);

    // ---- Step 1: propose 3 concepts (their own, roomier daily cap) ----
    if (mode === "concepts") {
      const { data: ideasUsed, error: ideasError } = await supabaseClient
        .rpc("increment_ai_usage", { usage_kind: "ideas", daily_limit: DAILY_IDEAS_LIMIT });
      if (!ideasError && ideasUsed === -1) {
        return json({ error: `You’ve asked for ${DAILY_IDEAS_LIMIT} sets of ideas today — it resets at midnight UTC. Try again tomorrow.` });
      }
      if (ideasError) { console.error("ai_usage (ideas) check failed:", ideasError); return json({ error: LIMIT_CHECK_FAILED }); }
      const conceptText = [
        section === "bar"
          ? `Propose 3 distinct cocktail ideas from these on-hand ingredients:`
          : `Propose 3 distinct recipe ideas from these main ingredients:`,
        ingList,
        "",
        ...constraints,
        "",
        `Call propose_recipes with exactly 3 ideas.`
      ].join("\n");
      const { input, error } = await runTool(CONCEPTS_PROMPT, "propose_recipes", CONCEPTS_SCHEMA, conceptText, { client: supabaseClient, task: "generate:ideas" });
      if (error) return json({ error });
      const concepts = Array.isArray(input?.concepts)
        ? input.concepts.filter((c: { title?: string; blurb?: string }) => c?.title && c?.blurb).slice(0, 3)
        : [];
      if (concepts.length === 0) return json({ error: "Couldn’t come up with ideas from those — try different or a couple more ingredients." });
      return json({ concepts });
    }

    // ---- Step 2: develop the chosen concept into a full recipe (capped) ----
    const concept = body.concept && typeof body.concept === "object" ? body.concept : null;

    // Enforce the per-user daily cap right before the paid call.
    const { data: usageResult, error: usageError } = await supabaseClient
      .rpc("increment_generation_usage", { daily_limit: DAILY_GENERATION_LIMIT });
    if (!usageError && usageResult === -1) {
      return json({ error: `You’ve used today’s ${DAILY_GENERATION_LIMIT} AI recipe generations — it resets at midnight UTC. Try again tomorrow.` });
    }
    if (usageError) { console.error("generation_usage check failed:", usageError); return json({ error: LIMIT_CHECK_FAILED }); }

    const fullText = [
      section === "bar"
        ? `Invent ONE cocktail (bar recipe) using these on-hand ingredients:`
        : `Invent ONE kitchen recipe using these main ingredients:`,
      ingList,
      "",
      ...(concept?.title
        ? [`The user picked this idea — develop it into the full recipe: "${String(concept.title)}"${concept.blurb ? ` — ${String(concept.blurb)}` : ""}.`, ""]
        : []),
      ...constraints,
      "",
      `Call save_recipe once with the finished recipe.`
    ].join("\n");

    const first = await runTool(SYSTEM_PROMPT, "save_recipe", RECIPE_SCHEMA, fullText, { client: supabaseClient, task: "generate:full" });
    if (first.error) return json({ error: first.error });
    let recipe = first.input;
    if (!isRecipe(recipe)) {
      return json({ error: "AI couldn’t make a recipe from those ingredients — try adding one or two more." });
    }

    // Safety net: even with the hard-lock prompt, never hand back a recipe that
    // names an allergen. One repair pass (same counted request), then reject.
    const hit = allergyHit(recipe, allergies);
    if (hit) {
      console.error("generate-recipe: allergen net tripped on", hit.label, "in", hit.item, "— repairing");
      const retry = await runTool(SYSTEM_PROMPT, "save_recipe", RECIPE_SCHEMA, allergenRepairText(fullText, hit), { client: supabaseClient, task: "generate:full-repair" });
      if (!isRecipe(retry.input) || allergyHit(retry.input, allergies)) {
        return json({ error: `That recipe ${allergenErrorText(hit)} — please try generating again.` });
      }
      recipe = retry.input;
    }

    recipe.section = section; // trust the request over the model for the section split
    normalizeCodex(recipe);
    return json({ recipe, ...(hit ? { allergen_repaired: hit } : {}) });
  } catch (err) {
    console.error("generate-recipe error:", err);
    return json({ error: "Something went wrong. Please try again." });
  }
});

// Always responds 200 so the browser's functions.invoke() reads { recipe } or { error }.
function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    headers: { ...corsHeaders, "content-type": "application/json" }
  });
}
