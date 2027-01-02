# Body: the gym log, Strength and Stamina

What the Doppelgänger app reads from this service, and the rules behind the two stats.

| Route | What it does |
| --- | --- |
| `GET /stats` | Strength and Stamina, 0–100, with coverage |
| `GET /stats/strength`, `GET /stats/stamina` | One stat's parts and its last 12 weeks |
| `GET /world?date=` | The figures the app compares with published studies, on any day. The app works its points and rank out from these |
| `GET /world/weeks` | The same, a week apart for 12 weeks |
| `GET /activities?date=&until=` | Activities by local day, with moving time (skill detection) |
| `GET/POST /gym/workouts`, `PUT/DELETE /gym/workouts/{id}` | The gym log |
| `GET /gym/exercises` | The picker: your lifts with their last weight, then the rest |
| `GET /gym/next` | The session whose turn it is, with weights from last time (`vitals/gym/next.py`) |
| `GET /gym/trained` | Sets of the last 14 days by the part of the body they train. Each set in the log says its `part` too (`vitals/gym/catalogue.py`) |
| `GET /training-plan` | Garmin's planned workouts for the week ahead, ticked off by what was recorded |
| `GET /days` | Sleep and training by day, for the app's comparisons |
| `POST /sync/today` | Fetch today's activities now, at most once per 10 minutes |
| `GET/PUT /body/settings` | Timezone, race goal, bodyweight |
| `GET /internal/users/{id}/world`, `/stats`, `/activities` | The app's nightly job, with `X-Service-Key` |
| `GET /internal/users/{id}/morning`, `POST .../sync/today` | The messages the app sends to phones, with the same key |

## Gym log

- A workout nobody has saved is a draft and follows Garmin. Once saved, a sync never changes it.
- A Garmin session within three hours of a workout logged by hand joins it; the typed weights stay.
- Deleting a recorded workout hides it, so the next sync does not bring it back.
- Dumbbell lifts are entered as the weight of one.

- `gym/catalogue.py` says which muscles each exercise is for and which it also uses. A session's
  `muscles` puts them together; sets of an exercise the watch couldn't name are counted apart.

## The stats

The app no longer shows these: its points and its rank both come from `GET /world`, because a fair
comparison needs age and sex. The two routes stay for clients that still ask for them.

The calibration lives in `stats/compute.py` as named constants. It knows nothing about age or sex.

- **Strength**: 75% the best estimated one-rep max (Epley, sets of 12 or fewer, last 12 weeks) in
  each main lift against bodyweight, 25% weekly volume over four weeks. Needs lifting in 6
  different weeks and 3 main lifts.
- **Stamina**: VO₂max trend (50%), 42-day fitness (30%) and, with a race goal, goal time against
  Garmin's prediction (20%).
- Under 80% coverage a stat is reported as not trusted, with what is missing in `progress`.

## Several people

The scheduled sync runs for every active account that holds Garmin tokens, with a pause between
them. Everyone's recent days are fetched before anyone's history, and the history and repair
budgets are divided between accounts. One account failing does not stop the others.

| Variable | Default | Purpose |
| --- | --- | --- |
| `VITALS_USER_GAP_SECONDS` | 45 | Pause between two accounts |
| `VITALS_SERVICE_KEY` | unset | Turns on `/internal`; at least 32 characters |
