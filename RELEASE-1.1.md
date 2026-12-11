# Test-trench ontology — Version 1.1 release candidate

Date: 11 December 2026. Revised from the uploaded Version 1.0 specification in response to the TDCC-NES review of 7 December 2026.

## Changes

- Retain the namespace and every Version 1.0 local term IRI. Correct the material, GWSW and AAT mappings; maintain local UTT classifications. Retain the original accuracy thresholds and clarify their basis and limits.
- Introduce `utt:heeftGeregistreerdePositie` from `utt:Waarneming` to `utt:GeregistreerdePositie`. Deprecate `utt:ImklKabelOfLeiding` and `utt:klicObjectId`, with replacement annotations. Registration is for traceability; automatic discrepancy detection is not implemented.
- Separate physical object types from utility disciplines. Introduce `utt:WaargenomenObjectType`, `utt:waargenomenObjectType` and `uttvoc:ObjectTypeScheme`. Move `aansluitleiding`, `inspectieput` and `kolk` to the new scheme without changing their IRIs. Keep `utt:waargenomenType` for disciplines.
- Refine the four observation subclass definitions and labels. Remove UTT-specific axioms on external properties; move relevant constraints into SHACL. Correct Dublin Core and SKOS declarations. Make actual concepts the entry points of their schemes. Remove the problematic GeoSPARQL import and explicitly declare the reused terms.
- Complete bilingual definitions and comments; preserve additional explanatory material as scope notes. Normalise wrapped text.
- Provide equivalent RDF serialisations, generated searchable documentation, a synthetic sample dataset, ten executable SPARQL queries and a single SHACL profile.

## Verification status before publication

All serialisations were parsed and checked for RDF graph equivalence using RDFLib. All ten queries execute on the synthetic example. Targeted local checks of the generated SHACL constraint subset passed on the synthetic and migrated original instance data; this is not a pySHACL report. Formal pySHACL and HermiT/Ask Wol verification is still required. Run `python validate_release.py` after installing RDFLib and pySHACL.

The external register could not be fully queried in this environment. The obsolete ten IMKL material IRIs are removed. Three replacement IRIs are directly supported by the review or retrieved official concept pages (concrete, asbestos-cement, HDPE). Five further replacements use codes documented in Geonovum's IMKL-derived IMEV material list (castIron, PE, PP, PVC, steel); confirm their individual live IRIs before treating them as fully verified. Gres and copper remain local without an asserted IMKL equivalence until corresponding values can be verified. The exact value IRIs for the additional theme and depth-reference alignments remain to be checked. Class-level references use the specific Thema concept or official published code-list resources where evidence supports them. GWSW identifiers follow the reviewers' versioned namespace and suffix guidance; independent live resolution and semantic-fit checks remain pending. See the accompanying mapping-review CSV in the local validation package for detail. No unsupported mapping is asserted for the two unverified materials.

The additional IMKL colour and protective-element classifications are not introduced here: the existing observed-colour string and distinct protective-element observations are retained. The review describes these additional lists as potential reuse, not a required new constraint.

This update contains Version 1.1 only. Earlier files and repository history are retained in GitHub; version-specific archive deployment is separate.

## Migration

The existing ontology namespace is unchanged. For field data, replace legacy literal `dcterms:format` values such as `"application/dxf"` with the corresponding format resource `uttvoc:cadTekening`; retain source MIME metadata in the source system. For the three relocated object-type concepts, change the predicate from `utt:waargenomenType` to `utt:waargenomenObjectType`. Review any application mappings and existing GraphDB instances before use. The original source data is not included in the public package. `examples/sample.ttl` is synthetic.

## Publication

Deploy the contents of this folder to the GitHub Pages publishing directory. Keep the existing repository name and persistent identifiers. The prepared `index.html` is a standalone generated documentation page, not the original WIDOCO or pyLODE layout. All root RDF download links point to the synchronised 1.1 graph. The separate W3ID configuration must be merged by the W3ID maintainers before the persistent identifiers resolve to the new targets. The package is not proof of a live deployment.

## Sources

- TDCC-NES, Review of the Universal Test Trench (UTT) ontology, version 1.0, 7 December 2026, pp. 1–5.
- Geonovum IMKL 3.0 standard: https://docs.geostandaarden.nl/kl/imkl/
- IMKL concept register: https://definities.geostandaarden.nl/imkl3/nl/
- IMKL value-list register: https://definities.geostandaarden.nl/imkl3wl/nl/
- Official Geonovum IMEV 2023 code list, §7.1.15: https://docs.geostandaarden.nl/imev/def-im-imev-20231031/
