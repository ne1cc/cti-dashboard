-- One row per NCT ID + intervention + ingestion run.
select
    ingestion_run_id,
    nct_id,
    intervention_name,
    intervention_type,
    intervention_description,
    intervention_normalized,
    source_json_hash
from {{ source('silver', 'registry_trial_interventions') }}
where nct_id is not null
