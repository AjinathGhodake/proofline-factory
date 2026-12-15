T08 Kind
build
Tries
3
Requirements
R9, R10, R11
Depends on
7
Started
5:45:30 PM
Finished
5:45:19 PM (-0.2 min)
Test
apps/web/src/pages/voyages/VoyageDetailPage.t08.test.tsx
Files to change
apps/web/src/pages/voyages/VoyageDetailPage.tsx
New files
-
Steps
In the Auto plan tab of VoyageDetailPage.tsx allow changing or clearing a tank assignment (updating the drawing immediately), show the broken compatibility/adjacency rules returned by the API as soon as they appear, and wire Approve plan to useApprovePlan so approval is blocked with the listed rules
Notes
failed after 3 attempts; last error: PREVIOUS ATTEMPT FAILED: the test still fails:

> @tankwise/web@1.4.0 test /Users/aj/workspace/target/apps/web
> vitest run src/pages/voyages/VoyageDetailPage.t08.test.tsx


 RUN  v4.1.12 /Users/aj/workspace/target/apps/web

 ❯ src/pages/voyages/VoyageDetailPage.t08.test.tsx (1 test | 1 failed) 35ms
acceptance test corrected once: The test fails because VoyageDetailPage internally uses the `useVesselTanks` hook which relies on React Query, but the test does not provide a `QueryClientProvider` nor mock that hook. Adding a mock for `useVesselTanks` (or wrapping with a provider) resolves the error without altering the intended b
failed after 3 attempts; last error: PREVIOUS ATTEMPT FAILED: the test still fails:

> @tankwise/web@1.4.0 test /Users/aj/workspace/target/apps/web
> vitest run src/pages/voyages/VoyageDetailPage.t08.test.tsx


 RUN  v4.1.12 /Users/aj/workspace/target/apps/web

 ❯ src/pages/voyages/VoyageDetailPage.t08.test.tsx (1 test | 1 failed) 34ms