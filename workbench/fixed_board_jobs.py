"""Registered built-in board check; never executes board prose, user paths or shell."""
import hashlib,json,time
from workspace_state import canon

ENTRY={'id':'verify_historical_bound_artifact_and_receipt','version':1}

def verify_group(db,supervisor,project,inbox):
    start=time.perf_counter_ns()
    checks=[]
    for hit in inbox.get('impact',[]):
        for edge in hit.get('path',[]):
            provider=edge['producer_slot'];consumer=edge['consumer_slot'];bound=edge['binding']
            row=db.execute('SELECT j.run,a.hash FROM slot_jobs j JOIN output_slots s ON s.id=j.slot '
                           'JOIN slot_approvals a ON a.run=j.run '
                           'WHERE s.project=? AND j.slot=? AND j.revision=? AND a.hash=?',
                           (project,provider,bound['version'],bound['sha256'])).fetchone()
            evidence=db.execute('SELECT j.revision FROM slot_jobs j JOIN output_slots s ON s.id=j.slot '
                                'WHERE s.project=? AND j.slot=? AND j.run=?',
                                (project,consumer,edge['run'])).fetchone()
            content=supervisor.get(row['run'])['result'] if row else None
            got=hashlib.sha256(canon(content).encode()).hexdigest() if content is not None else None
            consumer_record=supervisor.get(edge['run']) if evidence else None
            read=(consumer_record.get('inputs_read') or {}).get(provider) if consumer_record else None
            checks.append({'producer_slot':provider,'consumer_slot':consumer,'approved_version':bound['version'],
                           'approved_artifact_run':row['run'] if row else None,'approved_sha256':bound['sha256'],
                           'recomputed_sha256':got,'consumer_run':edge['run'],'actual_read_receipt':read,
                           'verified':bool(got==bound['sha256'] and read==bound)})
    return {'category':'fixed_local_script','registration':ENTRY,'scope':'historical_approved_bound_input',
            'status':'verified' if checks and all(x['verified'] for x in checks) else 'missing_or_nonmatching_evidence',
            'checks':checks,'elapsed_ms':(time.perf_counter_ns()-start)/1_000_000,
            'external_model_successful_calls':0,'token_usage':None,'token_usage_status':'not_applicable'}
