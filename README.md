# Replication package: Licensing of Agent Skills on GitHub

This package contains the scripts, intermediate results, result tables and manual validation results of the
paper *Licensing of Agent Skills on GitHub* (MSR 2027 Mining Challenge). It allows the study to be repeated
on the same input data, and each result of the paper to be recomputed or checked from the files included here.

The study answers three research questions:

- **RQ1.** To what extent are agent skills covered by a license, and which licenses do they use?
- **RQ2.** How often does a skill's license differ from the licenses of the repository that hosts it, and are such differences in conflict?
- **RQ3.** When a skill is copied into other repositories, do its copies keep the same files and the same license, or is the license lost in copying?

## 1. Overview of the pipeline

| Step | Script | Population it works on | Main outputs |
|---|---|---|---|
| 1. Preprocessing | `preprocessing/preprocess.py` | all 3,334,508 skill files of the GitSkills license-evidence view | `preprocessing/results/target_population.csv` (76,995 unique skills, 83,193 locations, 24,102 repositories), `filtering_funnel.csv` |
| 1'. Input files (alternative to step 1) | `preprocessing/rebuild_population_archive.py` | the 168,078 files of the population archive, listed in `data/input/archive_manifest.csv` | `population_archive/population_archive.tar.gz`, verified against Git blob hashes |
| 2. RQ1 | `licensing/results/rq1/rq1_licenses.py` | the 76,995 skills (83,193 locations) of the target population | `licensing/results/license_detection/`, `licensing/results/rq1/` |
| 3. RQ2 | `licensing/results/rq2/rq2_license_differences.py` | the shared population (skills whose own files declare exactly one license), at locations outside the repository root | `licensing/results/rq2/` |
| 4. RQ3 | `licensing/results/rq3/rq3_license_copies.py` | the skills of the shared population found in two or more repositories, with all their copies | `licensing/results/rq3/` |
| 5. Validation | drawn by the RQ1, RQ2 and RQ3 scripts | stratified samples of 240, 286 and 86 items | `manual_verification/` of each RQ (guides, checklists, labels) |
| 6. Figure | `figures/make_results_figure.py` | the RQ1, RQ2 and RQ3 result tables | Fig. 1 of the paper |

The steps must be run in this order: RQ2 and RQ3 reuse the license detection of RQ1 and do not scan any file again.

## 2. Contents of the package

```
replication_package/
├── README.md                       this file
├── requirements.txt                Python packages
├── data/
│   ├── input/                      input data of RQ1-RQ3: archive manifest, population index, license-file table
│   ├── license_compatibility/      OSADL matrix and Creative Commons charts used by RQ2 and RQ3 (see SOURCES.txt)
│   └── repo_archived_status.csv    archived status of the repositories (output of fetch_archived_status.py)
├── preprocessing/
│   ├── preprocess.py               preprocessing (Sections A-C)
│   ├── fetch_archived_status.py    archived status of repositories from the GitHub API (sub-step of preprocessing)
│   ├── collection_filter_sample.py validation sample of the skill-collection filter (sub-step of preprocessing)
│   ├── rebuild_population_archive.py  rebuilds the population archive from GitHub and verifies every file
│   └── results/                    target population, locations, associated files, filtering funnel, validation
├── licensing/results/
│   ├── license_detection/          ScanCode results of RQ1 Stage 1 (input of RQ1 Stage 2, RQ2 and RQ3)
│   ├── rq1/                        RQ1 script, per-skill results, tables/, manual_verification/
│   ├── rq2/                        RQ2 script, per-location results, tables/, manual_verification/
│   └── rq3/                        RQ3 script, per-skill and per-copy results, tables/, manual_verification/
└── figures/
    └── make_results_figure.py      Fig. 1 of the paper
```

All commands below are run from the `replication_package/` folder.

## 3. Requirements

- Python 3.11
- The packages in `requirements.txt`:

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

- **ScanCode Toolkit** (installed by `requirements.txt`) is needed only to run the license detection of RQ1 (Stage 1).
  On macOS with Apple silicon it also needs libmagic:

```bash
brew install libmagic
export TYPECODE_LIBMAGIC_PATH=/opt/homebrew/lib/libmagic.dylib
export TYPECODE_LIBMAGIC_DB_PATH=/opt/homebrew/share/misc/magic.mgc
```

- **fastText language identification model** `lid.176.bin`, needed only for preprocessing:

```bash
mkdir -p models
curl -L -o models/lid.176.bin https://dl.fbaipublicfiles.com/fasttext/supported-models/lid.176.bin
```

- The **license compatibility data** (OSADL matrix and Creative Commons charts) are included in
  `data/license_compatibility/`; nothing has to be downloaded. They are the exact copies used for the paper.
  Their sources and licenses (CC BY 4.0) are given in `data/license_compatibility/SOURCES.txt`.

## 4. Input data

**What the scripts run on.** The study uses GitSkills (snapshot of July 2026, DOI
[10.5281/zenodo.21875637](https://doi.org/10.5281/zenodo.21875637)) together with a *license-evidence view* of the same
repositories. The view re-fetched every repository of GitSkills at a recorded commit and stores, next to every
SKILL.md, the license-relevant files of the repository: LICENSE, LICENCE, COPYING and NOTICE files, READMEs, package
manifests and REUSE files. Every file is identified by its repository, commit, path and Git blob hash. The view is not
the official GitSkills release; results computed on the official release alone will differ.

**Included in `data/input/`** (the input of RQ1, RQ2 and RQ3):

| File | Rows | Content |
|---|---|---|
| `archive_manifest.csv` | 168,078 | every file of the population archive: name in the archive, repository, commit, path, Git blob hash, kind (SKILL.md, license file, README, manifest, REUSE file) |
| `population_index.csv` | 83,193 | every skill location of the target population: skill_id (the Git blob hash of the SKILL.md), repository, path, commit |
| `license_files_population.csv` | 84,905 | the rows of the view's license-file table for the files associated with the target population (used by RQ1 Stage 1 and RQ3); same columns as the full table |

The files themselves (the population archive, 476 MB) are not redistributed in this package, because they belong
to their authors and most skills carry no license. The archive is rebuilt from GitHub at the recorded commits, and
every file is checked against its Git blob hash, so the rebuilt archive has the same content as the one used for the
paper:

```bash
python preprocessing/rebuild_population_archive.py --manifest data/input/archive_manifest.csv \
    --index data/input/population_index.csv --out population_archive
```

The download is resumable; `population_archive/rebuild_report.csv` lists every file that is no longer available
on GitHub or no longer matches its hash. Such files are left out of the rebuilt archive; the published license
detection (`licensing/results/license_detection/`) still covers them, so all results can be recomputed without the
archive (Section 6).

**Not included: the full view, needed only for preprocessing** (`files.tar.gz` with all skill and license-evidence
files of the 253,408 repositories, `skills.csv`, `license_files.csv` with 5,010,955 rows, and `repo_metadata.csv`).
**[Data access: location of the full license-evidence view.]** Preprocessing reduces it to the files above.

## 5. Running the full pipeline

### Step 1: Preprocessing

Builds the target population from all skill files of the license-evidence view (requires the full view, Section 4).
To start from the included input data instead, rebuild the population archive (Section 4) and continue with Step 2.

1a. Apply the skill filters and the fork and star filters, and list the repositories whose archived status is needed:

```bash
python preprocessing/preprocess.py --data data --model models/lid.176.bin --out preprocessing/results
```

1b. Retrieve the archived status of these repositories from the GitHub API (requires the GitHub CLI, `gh auth login`).
The result of our run, retrieved in December 2026, is included as `data/repo_archived_status.csv`; this step may be
skipped to reuse it.

```bash
python preprocessing/fetch_archived_status.py \
    --repos preprocessing/results/repositories_for_archived_check.csv \
    --out data/repo_archived_status.csv
```

1c. Apply all filters, collect the license-relevant files of every skill location and build the population archive:

```bash
python preprocessing/preprocess.py --data data --model models/lid.176.bin \
    --out preprocessing/results --archive-out population_archive \
    --archived-status data/repo_archived_status.csv --sample-size 384 --seed 2027
```

Outputs: `target_population.csv`, `skill_locations.csv`, `skill_files.csv`, `filtering_funnel.csv` (Table I of the
paper), `language_summary.csv`, and `population_archive/`. Our run used 4 CPUs and 48 GB of memory and took several
hours. To resume after an interruption, add `--start-at B` or `--start-at C`.

1d. (Optional) Validation sample of the skill-collection filter:

```bash
python preprocessing/collection_filter_sample.py --data data --results preprocessing/results \
    --archived-status data/repo_archived_status.csv \
    --out preprocessing/results/collection_filter_validation --rule refined
```

The labelled samples of our validation are included in `preprocessing/results/collection_filter_validation/`.

### Step 2: RQ1, license coverage and license types

**Population:** the 76,995 unique skills (83,193 locations) of `target_population.csv`.

Check the ScanCode installation:

```bash
python licensing/results/rq1/rq1_licenses.py --self-test
```

Run Stage 1 (license detection with ScanCode) and Stage 2 (analysis):

```bash
python licensing/results/rq1/rq1_licenses.py \
    --archive population_archive/population_archive.tar.gz \
    --skill-files preprocessing/results/skill_files.csv \
    --license-files data/input/license_files_population.csv \
    --population preprocessing/results/target_population.csv \
    --out licensing/results
```

Outputs: `licensing/results/license_detection/` (file-level detection, reused by RQ2 and RQ3) and
`licensing/results/rq1/` (per-skill results, `tables/`, `manual_verification/`). Stage 1 is resumable.

### Step 3: RQ2, skill license against repository licenses

**Population:** RQ2 and RQ3 share one population, the skills whose own files declare exactly one license (RQ1);
skills with several (AND), alternative (OR), further or unidentifiable licenses are reported separately. RQ2 compares
the locations of these skills outside the repository root with the licenses of their repositories.

```bash
python licensing/results/rq2/rq2_license_differences.py \
    --archive population_archive/population_archive.tar.gz \
    --population preprocessing/results/target_population.csv \
    --compatibility data/license_compatibility \
    --out licensing/results
```

Outputs: `licensing/results/rq2/` (per-location results, `tables/`, `manual_verification/`). Table 4 contains the
secondary check with the GitHub repository license.

### Step 4: RQ3, files and licenses of copied skills

**Population:** the skills of the shared population (Step 3) whose SKILL.md appears in two or more repositories,
with all their copies, including copies without a license and copies at a repository root.

```bash
python licensing/results/rq3/rq3_license_copies.py \
    --archive population_archive/population_archive.tar.gz \
    --population preprocessing/results/target_population.csv \
    --license-files data/input/license_files_population.csv \
    --compatibility data/license_compatibility \
    --out licensing/results
```

Outputs: `licensing/results/rq3/` (per-copy and per-skill results, `tables/`, `manual_verification/`).

### Step 5: Manual validation

Each RQ script also draws the verification sample of its RQ (omitted with `--no-sample`): a sample stratified by
label, each stratum sized for a 90% confidence level and a 10% margin of error (240 skills for RQ1, 286 skill
locations for RQ2, 86 copied skills for RQ3), drawn with a fixed seed. The files of the sampled skills are not
redistributed in this package; they are recreated from the population archive by running the RQ script.

Each RQ folder contains in `manual_verification/`:

- `*_annotation_guide.pdf` (and its LaTeX source): the labelling procedure followed by the annotators;
- `*_verification_checklist_*.csv`: the sampled items (repository and path) with the automated result.

One annotator labels every item of each sample; a second annotator independently labels an overlapping subset of
30%, drawn at random within each label. Each `manual_verification/` folder also contains:

- `*_annotation_sheet*.xlsx`: the filled annotation sheets of both annotators;
- `comparison_rq*.csv`: every sampled item with the annotation next to the final automated label, from which the
  precision per label is counted.

The samples were drawn before the last correction of the license detection; the corrected detection was evaluated on
the same items. **[Precision per label for RQ1, RQ2 and RQ3, and Cohen's kappa between the annotators: to be added.]**

The labelled samples of the validation of the skill-collection filter are in
`preprocessing/results/collection_filter_validation/`.

### Step 6: Figure

```bash
cd figures
python make_results_figure.py --results ../licensing/results --out results_figure.pdf
cd ..
```

## 6. Recomputing the results without the raw data

The intermediate results and input tables included in the package are sufficient to recompute RQ1, RQ2 and RQ3
without ScanCode and without the population archive. The commands overwrite the included tables with the recomputed ones.

```bash
python licensing/results/rq1/rq1_licenses.py --skip-detection --no-sample \
    --population preprocessing/results/target_population.csv --out licensing/results

python licensing/results/rq2/rq2_license_differences.py --no-sample \
    --population preprocessing/results/target_population.csv \
    --compatibility data/license_compatibility --out licensing/results

python licensing/results/rq3/rq3_license_copies.py --no-sample \
    --population preprocessing/results/target_population.csv \
    --license-files data/input/license_files_population.csv \
    --compatibility data/license_compatibility --out licensing/results
```

## 7. Where each result of the paper comes from

| Paper | File |
|---|---|
| Table I (selection of the study population) | `preprocessing/results/filtering_funnel.csv` |
| Fig. 1(a), RQ1 coverage levels | `licensing/results/rq1/tables/rq1_table1_coverage_levels.csv` |
| RQ1 license types, categories and sources | `rq1/tables/rq1_table4` to `rq1_table7` |
| Fig. 1(b), RQ2 comparison labels | `licensing/results/rq2/tables/rq2_table1_comparison_labels.csv` |
| RQ2 population and exclusions | `rq2/tables/rq2_table6_population.csv` |
| RQ2 license pairs | `rq2/tables/rq2_table3_license_pairs.csv` |
| RQ2 secondary check (GitHub license) | `rq2/tables/rq2_table4_comparison_labels_github_license.csv` |
| RQ2 by number of repository licenses | `rq2/tables/rq2_table5_comparison_labels_by_number_of_repository_licenses.csv`, `rq2_table8` |
| Fig. 1(c), RQ3 population, license and file labels | `rq3/tables/rq3_table8_population.csv`, `rq3_table1`, `rq3_table3` |
| RQ3 copies without a license and their causes | `rq3/tables/rq3_table4_copies_by_license_status.csv`, `rq3_table5` |
| RQ3 where the license is declared | `rq3/tables/rq3_table6_license_source_by_license_label.csv` |
| Validation samples and labelling procedure | `rq1/`, `rq2/`, `rq3/manual_verification/` |

All proportions are reported with 95% Wilson confidence intervals in the tables.

## 8. Licenses

The scripts are provided for research and replication. The license compatibility data in
`data/license_compatibility/` are licensed under CC BY 4.0 by OSADL eG and Creative Commons, respectively
(see `SOURCES.txt`). The package does not redistribute skill files, which belong to their respective authors;
it refers to them by repository, commit, path and Git blob hash (`data/input/`).
