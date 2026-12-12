# PineDrama distribution and the "Who Paid for That?" series: research notes

Compiled 2 December 2026 from one working session. Every figure below has a source link.
Items marked **unverified** were not confirmed on a primary source and must be checked before scripting.

## 1. Decisions and open questions

### Decided in the session
- Fact-based series can run under DanDon Media. Dramatizations with invented dialogue go under a
  separate brand, with a "dramatization of documented events" notice in the opening credits.
- No retitling of the same episodes to get around exclusivity. Different products per platform instead.
- Release ladder for one arc:
  1. Vertical 1 to 1.5 minute episodes go to PineDrama first.
  2. Teasers, recaps and best-moment cuts run on TikTok, Facebook and YouTube from day one.
  3. Patreon gets a separately written 12 to 15 minute horizontal explainer plus the evidence file.
  4. After any first-release window, the vertical series goes to YouTube Shorts and Facebook Reels and
     the long cut goes public on YouTube.
- Research agents run on a cheaper model, one agent at a time.
- The series is an American history series, told in animation: how the country's systems evolved
  from the founding onward. Everything else on the slate is a season inside it.

### Still open (owner: Don)
1. Is DanDon Media a registered company? Drama Center is company-only.
2. Settled on 12 Dec: the series is American history. See section 6.
3. A commercially licensed video model. The Studio only makes still keyframes, and the configured
   image model (Qwen-Image-2.1) is licensed for non-commercial use.
4. Ollama Cloud key for cloud sessions: see section 8.

## 2. What PineDrama is

- ByteDance's free, ad-supported micro-drama app, run by a team inside TikTok. Launched in the US and
  Brazil in January 2026; over 100 million downloads by September 2026.
- It is a distribution platform. Series are supplied by third-party studios, most of them Chinese.
- Ads opened in September 2026: in the feed, the drama tab and between episodes, in the US, Brazil,
  Mexico, Indonesia, Vietnam and Thailand.
- Catalogue is romance, revenge and family melodrama, mostly AI-generated. It also carries live action,
  for example Issa Rae's *Screen Time* and the Nigerian *Billion Naira Bride*.
- No history or non-fiction series was found on it. Audience fit for our material is unproven.
- Not to be confused with "Pine Drama Studio", an unrelated open-source agent studio from Pine AI
  (released 13 November 2026) with four human sign-offs: design, storyboard, takes, final cut.

## 3. How to get on: TikTok Drama Center

The portal is drama.tiktok.com. The help centre and contract are behind a login, so most of this comes
from one studio's write-up of the help pages (Dawnwood, November 2026) and Chinese trade press.

| Item | Finding |
|---|---|
| Who can join | Companies only. Business licence, representative's ID, letter of authorisation, proof of address, signed contract |
| One entity, one organisation | Rule from 16 November 2026 |
| US | US bank accounts and US posting accounts are accepted |
| Series size | 30 to 300 episodes, 15 seconds to 20 minutes each (a minute or more recommended), 9:16 |
| Locked after submit | Episode count is fixed. A series or episode cannot be deleted, only a file replaced |
| Rights | Copyright chain per series. For AI work: credits with a rights notice, generation screenshots, project files |
| Music | Must be in TikTok's licensed library |
| AI flag | Declared at upload. TikTok overrides it if it disagrees |
| Translation | Machine subtitles in 17 languages, dubbing in 5. No opt-out found |
| Review | Copyright, video check, localisation, content. One studio: about 5 days, then 3+ weeks for the US |
| Pay | Monthly, against an invoice. A minimum invoice amount exists; the figure was not found |
| Prior work | Required for TikTok's separate mini-app route. Not stated for Drama Center upload |

### Rules reported from TikTok's notices (secondary sources)
- **Exclusive is by invitation.** Criteria include at least five new series a month; live action and
  local series preferred. We would be non-exclusive at the start.
- **Non-drama content is rejected.** A series needs a clear theme and storyline. A documentary or
  compilation format is at risk. Tell facts as a story with people in it.
- **"Hyping controversial topics" is banned** (October 2026 style notice).
- **Duplicate content:** the same finished video republished across accounts with only the title,
  cover, some shots or names changed. Reported scope is an organisation's linked posting accounts,
  that is, TikTok and PineDrama. No cross-platform clause was found.
- **Likeness:** unauthorised use of the likeness of actors, public figures or ordinary people,
  including AI face-swap, blending or synthesis. Nothing found on dead figures or stylised animation.
- **Penalties:** takedown, restricted distribution, withheld or adjusted payouts.

### Money (all secondary, conflicting)
- One practitioner report: about 45% of ad revenue to the producer; $1 to $5 per 10,000 plays
  non-exclusive, $20 to $45 exclusive. On that basis a million plays earns roughly $100 to $500.
- Incentive multipliers of "up to 20x" (January 2026) and "up to 100x" (June 2026) are reported for
  first-release, exclusive, local and AI animation titles.
- TikTok publishes no rate. Treat PineDrama as reach, with income from Patreon and YouTube.

### Unknown until we have a login or a TikTok representative
- First-release window length and pay. Whether exclusivity or the licence reaches a long cut.
- Genre tag list. Whether translation can be switched off. Minimum payout.
- Licence length, removal, sublicensing. One practitioner warns to itemise sublicensing and
  adaptation rights or the contract may assign them to the platform.
- Whether follows on a posting account carry over to our own TikTok page.

## 4. TikTok rules that apply to us

- **AI label:** mandatory for realistic AI scenes or people; encouraged for stylised animation.
- **Banned even when labelled:** fake authoritative sources or crisis events; public figures falsely
  shown being bullied, endorsing or being endorsed; likeness of private adults without permission.
- **Political advertising is banned.** Ads cannot reference or oppose officials, candidates or parties,
  or advocate on legislation, court outcomes or government policy. Organic posts are allowed.
  History with dead protagonists can be paid-promoted; current-events material cannot.

## 5. Copyright notes (not legal advice; get a rights review before the first upload)

- Facts are free. Wording, structure and scene construction are not.
- Public domain in the US in 2026: works published before 1931. Federal government records are free.
- Modern biographies: use several as fact sources. Do not adapt one.
- Martin Luther King's speeches are owned by his estate, which enforces. Tell how the speech was made
  and how it was covered; keep direct quotation to a phrase or two.
- News coverage is not public domain. Describing coverage is free; quoting it briefly for analysis is
  fair use, which is a defence, not a permission. A reporter quoting King does not clear King's words.

## 6. The series: American history in animation

Decided: one American history series, retelling the American story in animation and showing how its
systems evolved since the founding. Each season is one self-contained arc of 30 or more one-minute
episodes. Fact-based seasons run under DanDon Media. Any season with invented dialogue runs under the
separate dramatization brand.

Seasons, ordered by platform risk (lowest first):
1. The founding and how the systems were built (low: public domain records, all dead). Candidate
   opening arcs: the fight over the Bill of Rights, the Burr-Hamilton duel told from each side.
2. "Who Paid for That?": the space race and what federal spending built (low: government records).
   Research is half done, see section 7. Arcs: the payback claim (5 to 6 episodes), what Sputnik
   built: chips, the Internet, GPS (8 to 10), the myths: Velcro, Teflon, Tang, the pen (3 to 4),
   fighter jets: the F-16 and F-35 (5 to 6), privatizing space (5 to 6).
3. Watergate (low to medium: tapes and transcripts are government records).
4. Civil rights, 1940s to 1960s, and the split after 1965 (medium: King speech licensing; tell the
   speech through how it was built and how the press covered it).
5. Why some amendments may need amending (medium: it is an argument, show it as made by the people
   involved).
6. Trump (high on PineDrama: living sitting official, unknown political review, no paid promotion).
   Keep on existing channels until the Drama Center rules are read.

Shape of each arc: the claim or story everyone has heard, where it came from, who challenged it, what
survives. Each episode ends on the next contradiction.

Thesis line for season 2 that survives fact-check: "The government was the customer nobody else would
be, and the industries that followed were built on that." Hold "federal spending creates a net
surplus" as the question, not the premise.

Not yet decided: which season is produced first. Season 2 has the most research in hand; season 1 is
chronologically first and carries the least platform risk.

## 7. Evidence file for the first arcs

### The payback claims
- **7 to 1 (1971):** Midwest Research Institute estimated the average return on all US R&D, then
  assumed NASA matched it.
- **14 to 1 (1976):** Chase Econometrics, commissioned by NASA; 43% annual return claimed.
- **GAO audit:** with corrections, the NASA effect was statistically indistinguishable from chance.
  GAO added this was not proof of no effect.
- **NASA FY2023 impact report:** $75.6 billion output, $42.4 billion value added, 304,803 jobs, about
  $9.6 billion in federal, state and local tax, on about $27 billion spent. All same-year figures.
  It is circulation of the spending, not a return.

### The two modern studies
- **Kantor and Whalley, "Moonshot", American Economic Review, September 2025.** NASA contractor
  spending produced a local manufacturing multiplier of about 0.3 (1958 to 1972) and 0.4 after, below
  typical government spending. No productivity spillover detected. The authors call it a lower bound:
  it excludes NASA centres, universities and non-manufacturing. Funded by the US and Canadian science
  agencies and a real-estate research centre. One author directs a university centre that received
  Charles Koch Foundation and BB&T donations (disclosed). No independent published critique found.
- **Fieldhouse and Mertens, American Economic Review, November 2026.** Non-defense government R&D
  (NASA, NIH, NSF, energy): returns of 140% to 210%, about one-fifth of post-war business
  productivity growth, with a long lag. No reliable evidence of lasting gains from defense R&D
  within 15 years. Not commissioned by an agency.
- They measure different things: local factory output versus the whole economy over decades.

### What the space race and Cold War funding did
| Technology | Inventor | Government role |
|---|---|---|
| Transistor | Bell Labs, 1947 | Early defense buyer |
| Microchip | Kilby (Texas Instruments) 1958, Noyce (Fairchild) 1959 | Federal buyers took 94% of shipments in 1963, 37% by 1968. Apollo guidance computer used 60% of US output in 1963. Price fell from $50 (1962) to $0.63 (1973) |
| Internet | ARPANET, 1969 | Funded outright by ARPA, created February 1958; Sputnik "helped catalyze" it |
| GPS | Defense Department, approved 1973 | Grew from tracking Sputnik at Johns Hopkins. About $1.4 trillion in US benefits, 1980s to 2017 (rough order of magnitude) |
| Phone camera sensor | NASA Jet Propulsion Laboratory, early 1990s | Invented to shrink spacecraft cameras |
| Early computers | Army, Census | Government funded about 60% of computer research in the 1950s |

### Myths (NASA's own FAQ)
Velcro (Swiss engineer, 1940s), Teflon (DuPont, 1938), Tang (General Foods, 1957), the space pen
(Paul Fisher's own company and money; NASA tested it and paid $2.95 each). NASA made them famous.

### Privatizing space
- NASA earns almost nothing from licensing: $3.1 million in 2016, $1.7 million in 2020.
- Falcon 9: NASA's cost model said about $4 billion the traditional way; actual about $390 million.
- Cargo savings with SpaceX: $1.4 to $4 billion. Crew seat: about $55 million (SpaceX), $80 million
  (Soyuz), $90 million estimated (Boeing).
- The case against: SpaceX is the only US crew provider; Starliner uncertified after a 2024 test that
  left two astronauts on the station for nine months; Musk said he would decommission Dragon in June
  2025, then reversed; NASA underused its data rights with Boeing; over $9.8 billion of public money
  in commercial crew with no stake in the upside; private stations planned after 2030.
- Honest framing: "we saved money and gave up control".

### Fighter jets
- F-35: lifetime cost over $1.9 trillion; acquisition $485.2 billion, $89.5 billion over the 2012
  baseline; mission-capable rate fell from 67% to 44% (FY2021 to 2025).
- F-16: development estimate $580.3 million (1975); more than 4,600 built; 29 countries.

### Totals
- Apollo: $25.8 billion then, about $309 billion in 2025 dollars.
- US space economy, 2023: $142.5 billion of GDP, 373,000 private jobs. The Commerce Department said
  in March 2026 it will no longer regularly produce these figures.

### Unverified, check before scripting
- Split of early chip sales between the Minuteman missile and Apollo.
- Government share of early computer sales (as opposed to research).
- A lifetime F-16 export total.
- The formal author disclosure pages for both modern studies.
- A "77% return" figure a newspaper column attributed to the 2025 study.
- The Washington Post's later acknowledgement that it underplayed King's 1963 speech.
- Details of the Burr-Hamilton seconds' conflicting accounts.
- The patent rules for older NASA contracts.

## 8. Cloud session setup

- A personal cloud environment named `ccc-origination` was created for this repo on 2 December 2026.
  It has no extra hosts, variables or setup script.
- Calls to `ollama.com` are refused until an Ollama Cloud key is saved on that environment as a
  network secret for the host `ollama.com`. Saving the key also opens the host.
- The repo reads `OLLAMA_BASE_URL` (default `http://localhost:11434`) and mentions `OLLAMA_CLOUD_KEY`.
- A Llama model called from Python has no web search. A search-and-fetch loop has to be written
  around it. Suggested split: Llama for bulk drafting, a stronger model for fact-checking.

## 9. Sources

### PineDrama and Drama Center
- https://drama.tiktok.com/
- https://dawnwood.ai/guides/tiktok-drama-center/
- https://www.thepaper.cn/newsDetail_forward_34606514 (27 November notices)
- https://www.thepaper.cn/newsDetail_forward_34538321 (one entity, one organisation)
- https://www.thepaper.cn/newsDetail_forward_34393622 (exclusive by invitation)
- https://www.thepaper.cn/newsDetail_forward_34241224 (October style notice)
- https://m.thepaper.cn/newsDetail_forward_32313238 (partnerships open, January 2026)
- https://www.baijing.cn/article/57195 (practitioner rates)
- https://developers.tiktok.com/docs/en/industry-qualification-review
- https://muhorizon.org/articles/tiktok-mini-drama-onboarding-guide-business-verification-industry-qualification/
- https://technode.com/2026/10/23/bytedances-pinedrama-targets-overseas-growth-with-an-ecosystem-behind-its-free-model/
- https://m.jiemian.com/article/15214302.html
- https://www.jiemian.com/article/15187619.html
- https://www.nbd.com.cn/articles/2026-10-13/4603635.html
- https://www.tmtpost.com/8181447.html
- https://eu.36kr.com/en/p/4042034015982720
- https://www.thinkchina.sg/society/big-read-chinas-ai-micro-drama-empire-goes-global-along-its-tools-and-tropes
- https://www.technologyreview.com/2026/05/15/1137326/chinese-short-dramas-ai/
- https://www.ai-drama.ai/blog/pinedrama-review
- https://theconversation.com/tiktoks-popular-microdramas-shrink-tv-into-bite-sized-chunks-280422
- https://generatedworlds.com/guides/publish-and-monetize-short-drama-on-pinedrama
- https://www.axisaistudios.com/blog/tiktok-s-pinedrama-what-the-launch-means-for-vertical-drama-distribution
- https://www.solidlabs.com/blog/branded-microdramas
- https://kompozy.io/how-to/make-a-tiktok-microdrama
- https://neurocartel.com/en/blog/pine-drama-studio-open-source-ai-series
- https://www.chinadaily.com.cn/a/202611/11/WS6af3bb72e4b03ebf8519bac6.html
- https://english.bjinternetcourt.gov.cn/2026-05/08/c_843.htm

### TikTok policy
- https://www.tiktok.com/support/faq_detail?id=7636670084747893268 (AI-generated content)
- https://www.tiktok.com/community-guidelines/integrity-authenticity
- https://www.elections.wa.gov.au/sites/default/files/LGE2025/Political%20Advertising%20One-%20Pager.pdf
- https://disinfocode.eu/reports/tiktok/5?chapterId=42&commitmentId=204

### Space economy
- https://www.nasa.gov/wp-content/uploads/2024/10/final-fy23-nasa-ecomomic-impact-report.pdf
- https://www.gao.gov/assets/pad-78-18.pdf
- http://hdl.handle.net/2060/19730004253
- https://www.nationalacademies.org/read/18801/chapter/4
- https://pubs.aeaweb.org/doi/pdf/10.1257/aer.20220540
- https://www.nber.org/papers/w31471
- https://www.aeaweb.org/research/public-rd-growth-moonshot
- https://www.aeaweb.org/articles?id=10.1257%2Faer.20231684
- https://www.dallasfed.org/research/papers/2023/wp2305
- https://www.aeaweb.org/articles?id=10.1257%2Faer.20221365 (Gross and Sampat, WWII research)
- https://direct.mit.edu/rest/article/107/1/14/114751/The-Intellectual-Spoils-of-War-Defense-R-amp-D
- https://computerhistory.org/blog/silicon-chips-take-man-to-the-moon/
- https://www.computerhistory.org/siliconengine/aerospace-systems-are-first-the-applications-for-ics-in-computers/
- https://historyofcomputercommunications.info/section/2.20/The-Integrated-Circuit-1959/
- https://web.archive.org/web/20060512020041/http:/vesuvius.jsc.nasa.gov/er/seh/economics.html
- https://www.jpl.nasa.gov/news/national-inventors-hall-of-fame-taps-former-jpl-engineer/
- https://www.darpa.mil/about/innovation-timeline/arpa-is-born
- https://www.rti.org/publication/economic-benefits-global-positioning-system-gps
- https://www.nationalacademies.org/read/10281/chapter/12
- https://spinoff.nasa.gov/faq
- https://www.nasa.gov/technology/tech-transfer-spinoffs/space-pens-pencils-and-how-nasa-takes-notes-in-space/
- https://www.planetary.org/space-policy/cost-of-apollo
- https://www.bea.gov/data/special-topics/space-economy

### Privatization and fighters
- https://www.nist.gov/system/files/documents/2025/01/30/Federal%20Laboratory%20Technology%20Transfer%20Report_FY2020_R.pdf
- https://www.nasa.gov/wp-content/uploads/2015/01/586023main_8-3-11_nafcom.pdf
- https://ntrs.nasa.gov/api/citations/20170008895/downloads/20170008895.pdf
- https://oig.nasa.gov/wp-content/uploads/2024/02/IG-20-005.pdf
- https://oig.nasa.gov/wp-content/uploads/2023/10/ig-24-001.pdf
- https://oig.nasa.gov/wp-content/uploads/2026/06/final-report-ig-26-011-nasas-management-of-its-commercial-crew-program.pdf
- https://oig.nasa.gov/wp-content/uploads/2026/01/2025-report-on-nasas-top-management-and-performance-challenges.pdf
- https://www.reuters.com/business/aerospace-defense/spacex-will-decommission-dragon-spacecraft-musk-says-feud-with-trump-escalates-2025-06-05/
- https://www.gao.gov/assets/gao-25-107632.pdf
- https://www.gao.gov/products/gao-27-108713
- https://www.gao.gov/products/gao-26-108113
- https://www.af.mil/About-Us/Fact-Sheets/Display/Article/104505/f-16-fighting-falcon/
- https://www.lockheedmartin.com/content/dam/lockheed-martin/aero/documents/F-16/26-01416_001_F-16FastFacts_11_2026.pdf
