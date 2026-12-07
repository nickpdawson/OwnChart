# Spike: can OwnChart write immunizations to Apple Health?

Issue: ownchart#32 (journey J12, step 6). Date: 2026-12-06. Status: findings final; product ruling pending.

## Answer

No. On the iOS 27.2 SDK, no public HealthKit API lets a third-party app write an immunization, or any other clinical record, to Apple Health. The SDK blocks it two ways: there is no public way to create a clinical record object, and HealthKit throws if an app asks for permission to write one (observed for the immunization type on a simulator). Apple Health accepts verifiable vaccination records only as signed credentials (SMART Health Cards or EU Digital COVID Certificates) from the issuer, and OwnChart cannot sign as the pharmacy or the state registry that gave the vaccine.

What OwnChart could honestly do, once J12 builds it: hold the record with citations, export it as FHIR `Immunization` resources, read immunizations the user already has in Apple Health (with permission), and point the user to the issuer's own SMART Health Card where the issuer offers one. Today OwnChart has no immunization model and no `Immunization` export (see "Where OwnChart stands today").

## What was inspected

- Xcode 27.2 (27B52), iPhoneOS SDK 27.2 (build 24B8118):
  `iPhoneOS27.2.sdk/System/Library/Frameworks/HealthKit.framework/Headers/*.h`,
  `Modules/HealthKit.swiftmodule/arm64e-apple-ios.swiftinterface`, and `HealthKit.tbd`.
- A Swift type-check against that SDK (`swiftc -typecheck`, target iOS 26.0).
- A runtime probe on an iOS 27.0 simulator (runtime 24A434): a minimal SwiftUI app with the HealthKit and `health-records` entitlements, ad-hoc signed. The simulator was deleted afterwards.

Nothing here comes from memory of older SDKs; every symbol below is cited from the files above.

## Finding 1: no public way to create a clinical record

| Symbol | Where | What it says |
|---|---|---|
| `HKClinicalRecord` | `HKClinicalRecord.h:31` | `@interface HKClinicalRecord : HKSample`; every property is `readonly` (`clinicalType` :33, `displayName` :40, `FHIRResource` :46) |
| `HKClinicalRecord` init | `HKClinicalRecord.h:48-49` | `- (instancetype)init NS_UNAVAILABLE;` and `+ (instancetype)new NS_UNAVAILABLE;`. No other initializer is declared |
| `HKFHIRResource` | `HKFHIRResource.h:39`, :77 | all properties `readonly`; `- (instancetype)init NS_UNAVAILABLE;` |
| `HKVerifiableClinicalRecord` | `HKVerifiableClinicalRecord.h:63`, :126-127 | `HKSample` subclass, all properties `readonly`; `init` and `new` are `NS_UNAVAILABLE` |
| `HKClinicalTypeIdentifierImmunizationRecord` | `HKClinicalType.h:27-28` | "A type identifier for records of vaccine administration." A type to query, not a writable sample class |
| `HKFHIRResourceTypeImmunization` | `HKFHIRResource.h:24` | resource-type constant for reading the FHIR JSON behind a record |
| Swift overlay | `arm64e-apple-ios.swiftinterface:161-163, 501-513, 617` | adds only `HKClinicalType(_:)`, `HKVerifiableClinicalRecordQueryDescriptor` (a read query) and `HKSamplePredicate.clinicalRecord(type:predicate:)` (a read predicate). No initializer for any clinical record |

Type-check result against the SDK: `HKClinicalRecord()`, `HKFHIRResource()` and `HKVerifiableClinicalRecord()` each fail with `error: 'init()' is unavailable`.

`HKHealthStore.saveObject:withCompletion:` (`HKHealthStore.h:177`) and `saveObjects:withCompletion:` (:184) take any `HKObject`, but an app has no public way to build a clinical one to pass in.

The search for `immuniz` and `vaccin` across all public headers finds the read-side symbols above, `HKVerifiableClinicalRecordCredentialTypeImmunization` (`HKVerifiableClinicalRecord.h:42`, a filter value for the read query), and two doc comments (`HKVerifiableClinicalRecord.h:91`, `HKFHIRResource.h:51`). The Swift interface has no matches.

Apart from read queries such as `HKVerifiableClinicalRecordQuery`, the one public initializer for a clinical value type is `HKClinicalCoding` `initWithSystem:version:code:` (`HKClinicalCoding.h:49`). It builds a code value (a system plus a code), not a record, and nothing in the public API accepts it as part of a clinical record to save.

## Finding 2: HealthKit refuses write permission for clinical types

`requestAuthorizationToShareTypes:readTypes:completion:` (`HKHealthStore.h:82`) accepts any `HKSampleType`, and `HKClinicalType` is one (`HKClinicalType.h:65`), so a write request compiles. At runtime the iOS 27.0 simulator stops it before any prompt:

```
*** Terminating app due to uncaught exception 'NSInvalidArgumentException',
reason: 'Authorization to share the following types is disallowed:
HKClinicalTypeIdentifierImmunizationRecord'
  -[HKHealthStoreImplementation _throwIfClinicalTypesRequestedToShare:]
  -[HKHealthStoreImplementation _validateAuthorizationRequestWithShareTypes:readTypes:]
```

The throw happens in argument validation, before the entitlement and signing checks. (In the same ad-hoc-signed probe, the read request reached those checks and failed with "Missing application-identifier entitlement", as expected without a provisioning profile. The read path is not in question; this only shows the write refusal does not depend on signing.)

This is a simulator result, not a device result. The same validation lives in the shared HealthKit framework, but a device check would make it airtight.

## Finding 3: the only entitlement is for reading

The developer portal's capability list (Xcode's `DVTPortalCachedPortalCapabilities.json`) defines two values for `com.apple.developer.healthkit.access`: `health-records` ("Enable access to clinical data types.") and `verifiable-health-records` ("Enable select apps to access verifiable health records"). The second is marked `isPublic: false` and must be requested from Apple through a form. Both are read access; no write variant exists. Reading clinical records also needs `NSHealthClinicalHealthRecordsShareUsageDescription` in Info.plist, and `supportsHealthRecords` (`HKHealthStore.h:57`) must be checked first.

## Finding 4: private symbols are not an option

`HealthKit.tbd` exports symbols that appear in no public header or Swift interface, including `HKVaccinationRecord`, `HKVaccinationRecordType`, `HKMedicalHistoryImmunizationRecord` and key paths such as `_HKVaccinationRecordPatientReportedKeyPath` and `_HKVaccinationRecordLotNumberKeyPath`. They suggest Apple is building a vaccination model inside Health. They are private API: App Store Review Guideline 2.5.1 forbids them, and they can change without notice. OwnChart must not use them. If a later SDK makes them public, this spike should be rerun.

## Finding 5: the SMART Health Card path

How a vaccination gets into Apple Health today:

- The issuer (the clinic, pharmacy or state immunization registry) produces a SMART Health Card: a JWS signed with ES256 (P-256) whose `iss` is an https URL; the public keys live at `<iss>/.well-known/jwks.json`. The payload is a FHIR Bundle at `vc.credentialSubject.fhirBundle` holding a `Patient` and `Immunization` resources. ([HL7 SMART Health Cards spec](https://hl7.org/fhir/uv/smart-health-cards-and-links/cards-specification.html))
- It reaches the user in one of three ways: a QR code (`shc:/` followed by the JWS as digit pairs), a `.smart-health-card` file (`application/smart-health-card`), or a link. Apple's "Add to Apple Wallet and Health" button rewrites `shc:/` to `https://redirect.health.apple.com/SMARTHealthCard/#…` and is only for an organization's own HealthKit-compatible verifiable records. ([Apple guidelines](https://developer.apple.com/health-fitness/add-to-apple-wallet-and-health-guidelines/))
- The user scans the QR code with Camera, opens a saved image through Live Text, or taps the download link, then taps "Add to Wallet & Health". Apple's support page describes this for COVID-19 vaccination, test result and recovery records only, and says records can be downloaded only "if your vaccine or test result provider supports this format." ([Apple Support 102467](https://support.apple.com/en-us/102467))
- Apps can read these records once the user picks them, through `HKVerifiableClinicalRecordQuery` (`HKVerifiableClinicalRecordQuery.h:27`, deprecated in Swift for `HKVerifiableClinicalRecordQueryDescriptor`). There is no API to add one.

Why OwnChart cannot produce a card Apple Health would treat as the record:

- The signature is the issuer's claim that it gave the vaccine. Only the pharmacy or registry holds its private key. A card OwnChart signs would name the user's own server as the issuer, which is a different claim ("this person's server says so") and not a verifiable vaccination record.
- Trust is up to each verifier: "Anyone can issue Health Cards, and every verifier can make its own decision about which issuers to trust" (HL7 spec). The common US trust list, the VCI directory, limits listing to health systems, pharmacy chains, labs, payers and government agencies, with registration, attestation and review ([VCI directory](https://github.com/the-commons-project/vci-directory)). A self-hosted personal server qualifies for none of these.
- Apple does not publish which issuers Health accepts. Whether Health would import a self-signed card is undocumented and untested here, and doing it would misstate where the record came from.

What issuers provide: many US states and some pharmacies issued SMART Health Cards for COVID-19 doses from 2021; issuers listed in the CommonTrust registry include states, pharmacies, and providers using Epic MyChart or Cerner portals ([CommonTrust registry](https://www.commontrustnetwork.org/verifier-list)). This spike did not confirm a current download flow for any specific pharmacy, and found no evidence that pharmacy cards cover non-COVID vaccines. A pharmacy's printable vaccination history PDF carries no signature, so it can never become a verifiable record by itself.

## Where OwnChart stands today

- Epic, Cerner and other FHIR connectors already fetch `Immunization` resources, but they are stored as `procedure` facts (`api/ownchart/routes/connectors.py`, the `Immunization` → `procedure` map), so there is no immunization model yet (J12 step 2).
- The server's HealthKit registry knows `HKClinicalTypeIdentifierImmunizationRecord` (`api/ownchart/ingest/healthkit.py`), but the iOS app deliberately does not request clinical types: clinical records come in through server-side FHIR and C-CDA connectors.
- Nothing in OwnChart writes to Apple Health; the iOS app's HealthKit write-permission text says it never writes.
- There is no FHIR `Immunization` export yet, and facts do not yet carry an immunization type. The Immunizations section, export and copy below all depend on J12 steps 2-5.

## Ruling options (J12 step 6)

**Option 1 — Hold, cite, export; explain the boundary (recommended).** Once J12 steps 2-5 land, OwnChart keeps the immunization as cited facts, exports FHIR R4 `Immunization` resources, and states plainly that apps can't add vaccination records to Apple Health, which accepts verifiable ones only when the record holder signs them. Where the record came from a pharmacy or state registry, the UI tells the user to get that issuer's own SMART Health Card if it offers one. No iOS work. This matches what the API allows and the "honest about scope" rule.

**Option 2 — Option 1, plus reading what Apple Health already has.** The iOS app asks to read `HKClinicalTypeIdentifierImmunizationRecord` records and, when the user picks them, verifiable records through `HKVerifiableClinicalRecordQueryDescriptor`, then sends them to the server to merge with pharmacy-PDF and FHIR rows (J12 step 3). Gains: a second source per dose, and the issuer's signature kept as evidence. Costs: the `health-records` entitlement, likely the request-only `verifiable-health-records` entitlement (Apple must approve it) for the verifiable-record query, `NSHealthClinicalHealthRecordsShareUsageDescription`, more App Review scrutiny, a device test, and a reversal of the current "no clinical types on iOS" stance. It should be its own issue after Option 1 ships.

**Option 3 — OwnChart issues its own SMART Health Card (not recommended).** Sign a card with a key held by the user's server. It would not be a verifiable record from the pharmacy, no trust directory would list it, Apple's handling is undocumented, and presenting it in Health or Wallet next to issuer-signed cards misstates provenance. This conflicts with the doctrine on evidence and honest scope.

## Draft copy (for Option 1; ships only with J12 steps 2-5; `docs-site` owns the final wording)

Immunizations section, footer:

> OwnChart keeps your vaccination history with links to the page each dose came from. You can export it as FHIR Immunization records.
>
> Apps can't add vaccination records to Apple Health. Health gets them from providers you connect in the Health app, or as a verifiable record (a SMART Health Card) signed by the pharmacy, clinic or state registry that holds your record. OwnChart can't sign for them, so it doesn't add records to Apple Health. If your pharmacy or state offers a SMART Health Card, get it from them and add it to Apple Health directly.

Ask, when no record matches:

> I don't see a record of that vaccine in your OwnChart record. That doesn't mean you never had it; it may be held by a pharmacy, clinic or your state registry that isn't connected here.

Export screen, next to the FHIR option:

> Exports Immunization resources you can give to a clinic or another app. This file is not a signed vaccination card.

## Rerun this spike when

- a new SDK declares a public initializer for any clinical or vaccination record, or makes `HKVaccinationRecord` public;
- Apple documents an app-facing path to add verifiable records, or extends Health's verifiable records past COVID-19;
- OwnChart takes up Option 2 (needs a device test with a real provisioning profile).
