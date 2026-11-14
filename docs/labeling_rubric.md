# Labeling rubric

This rubric defines the ground truth that `signal-scorer evaluate` measures against.
Every label is a value from a **fixed list**, and the pipeline's LLM schema uses the same
lists (`src/signal_scorer/models.py`; a test fails if this file and the code drift apart).
So "accurate" means an exact match, not a judgment call made after the fact.

## Rules for the labeler

1. **Label blind.** Do not look at pipeline output, `out/`, the run database, or v1's
   `accounts.csv` (it has an `ats` column) before your labels are done.
2. **Use public sources only:** the company homepage, its careers page, and its LinkedIn
   company page. Spend at most ~3 minutes per account.
3. **`unsure` means "I looked and couldn't determine it."** Choose it rather than guessing.
   The eval skips `unsure` (and blank, i.e. not yet labeled) for that field and reports how
   many there were. The labeling tool (`signal-scorer label`) offers it in every dropdown.
4. **Don't change labels after seeing results**, except to fix a typo or a value that
   breaks a rule here. Record any such change in `notes`.
5. **Spreadsheet warning:** Excel and Google Sheets turn `1-10` into a date (10-Jan) and
   `11-50` into Nov-1950. Format the `employee_band` column as **Plain text** before typing.
   The eval rejects any value that isn't on the list below, so you'll find out if it happened.

## Columns in `data/labels/ground_truth.csv`

| column | values |
|---|---|
| `domain` | pre-filled; don't edit |
| `industry` | one value from the industry list |
| `employee_band` | `1-10`, `11-50`, `51-200`, `201-1000`, `1000+` |
| `business_model` | `B2B`, `B2C`, `both` |
| `ats` | `greenhouse`, `lever`, `ashby`, `other`, `none` |
| `tier` | `A`, `B`, `C`, `DQ` |
| `notes` | free text (optional) |

---

## industry (15 values)

**Rule:** classify by the company's **primary product: what the homepage hero headline
sells**, and who buys it. Don't classify by the technology it uses. An "AI-powered sales
tool" is `sales_marketing`, not `data_ai`.

| value | includes | examples of the kind (not from the label set) |
|---|---|---|
| `sales_marketing` | CRM, sales engagement, revenue intelligence, marketing automation, ad tech, customer messaging and engagement, SEO and web-content tools for marketers | HubSpot, Marketo |
| `customer_support` | help desk, customer service, contact center, experience and survey management | Zendesk |
| `developer_tools` | tools whose buyer is an engineering team: CI/CD, hosting and deploy, APIs sold to developers, observability and monitoring, feature flags, code search, API gateways, communication APIs | GitHub, Postman |
| `data_ai` | databases, data pipelines and ETL, warehouses, product analytics, BI, ML/AI model platforms and data-labeling | Snowflake, OpenAI |
| `security` | cybersecurity, identity and access, endpoint/cloud/email security, compliance automation | CrowdStrike |
| `fintech` | payments, banking, lending, spend management, consumer investing, crypto exchanges, insurance tech | Plaid |
| `hr_workforce` | HR, payroll, benefits, recruiting, performance management, employer-of-record | Workday |
| `productivity_collaboration` | work and project management, docs, file storage, internal chat and video, design tools, scheduling, forms, enterprise search, no-code builders, automation (iPaaS) | Notion, Zoom |
| `healthcare` | telehealth, care delivery, health records, clinical or medical software, consumer health | Teladoc |
| `commerce_marketplaces` | e-commerce platforms, point-of-sale, online marketplaces, delivery, travel booking, ticketing | Shopify, Etsy |
| `education` | online courses, learning platforms, edtech for schools | Khan Academy |
| `transportation_logistics` | freight, shipping, fleet management, ride-hailing, autonomous vehicles | Uber Freight |
| `media_social` | social networks, streaming, gaming, publishing, community platforms | Twitch |
| `hardware_devices` | the main product is physical: devices, robotics, sensors, defense hardware, connected fitness | GoPro |
| `other` | none of the above fits; write why in `notes` | |

**Tie-breakers, in order:**
1. If the hero headline names a buyer ("for sales teams", "for developers"), use that buyer's category.
2. Payments and money movement go to `fintech` even when sold to developers via API.
3. Physical product plus software subscription goes to `hardware_devices` if you can't use the software without buying the device.
4. Still tied? Pick the category of the product listed first in the site's main navigation.

## employee_band

**Source of truth:** the **"Company size"** shown on the company's LinkedIn page
(the self-reported range, *not* the "N associated members" count).

| LinkedIn shows | label |
|---|---|
| 0-1, 2-10 | `1-10` |
| 11-50 | `11-50` |
| 51-200 | `51-200` |
| 201-500, 501-1,000 | `201-1000` |
| 1,001-5,000 and above | `1000+` |

If LinkedIn isn't available, use a headcount the company states on its own site
("500+ employees" → band containing 500). Otherwise choose `unsure`. `1000+` means 1,001 or more.

## business_model

**Rule:** who pays for the main product?

- `B2B`: businesses, governments, schools, or other organizations pay. Freemium tools
  that individuals use **for work** are `B2B`.
- `B2C`: individual consumers pay, for personal use. Two-sided marketplaces where the
  end customer is a consumer (rides, food delivery, home rentals) are `B2C`.
- `both`: the homepage or pricing page shows a **separate, named consumer offering and a
  separate business offering**, each a real product line (e.g. personal plans *and* a
  business/teams product sold to organizations). One "for teams" upsell on a consumer
  app doesn't count unless it has its own pricing page.

## ats

Open the careers page, click into any job, and check the host in the URL or the apply form.

| you see | label |
|---|---|
| `boards.greenhouse.io`, `job-boards.greenhouse.io`, or `gh_jid=` in the URL | `greenhouse` |
| `jobs.lever.co` | `lever` |
| `jobs.ashbyhq.com` | `ashby` |
| any other system (Workday, SmartRecruiters, iCIMS, Rippling…) | `other` |
| no open jobs listed anywhere | `none` |

## tier: your judgment of fit, made against this fixed ICP

**The ICP (fixed before labeling; the scorer must implement the same intent):**
we sell a revenue-intelligence tool to **B2B software companies that are actively building
their go-to-market team** (hiring sales, sales development, RevOps, or marketing roles).
The sweet spot is 51-1000 employees.

| tier | meaning |
|---|---|
| `A` | B2B software, 51-1000 employees, **and** has open sales/SDR/RevOps/marketing roles right now. A rep should call this quarter. |
| `B` | B2B software that misses **one** of: the 51-1000 size range, or open GTM roles. |
| `C` | B2B (or `both`) but misses two or more of the A criteria, or the product isn't software. Not a priority. |
| `DQ` | `B2C` business model, **or** fewer than 11 employees, **or** a direct competitor (sells revenue intelligence / conversation intelligence). |

Check DQ first, then A, then B; anything left is C.
