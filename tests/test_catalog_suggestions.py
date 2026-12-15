from flask import Flask
from types import SimpleNamespace
from unittest.mock import patch
from apps import db
from apps.catalogs import catalog_suggestions as s
from apps.databases.models import AssetTypes, Protocols, MethodologyCatalogue, AssetTypeSuggestion, CatalogSuggestionReservation, CatalogRevision, ThreatCatalogue, ToolCatalogue, MacmChecks, Capec, CapecThreatRel, CapecToolRel, PentestPhases, ToolPhaseRel
app=Flask(__name__)
app.config.update(SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://', WTF_CSRF_ENABLED=False)
db.init_app(app)
app.add_url_rule('/submit', endpoint='catalogs_blueprint.submit', view_func=lambda: '', methods=['POST'])
app.add_url_rule('/review', endpoint='catalogs_blueprint.review', view_func=lambda: '', methods=['POST'])
for name in s.CATALOGS:
    app.add_url_rule('/'+name, endpoint='catalogs_blueprint.'+(s.CATALOGS[name].endpoint or name), view_func=lambda: '')
user=SimpleNamespace(id=1,is_authenticated=True,has_role=lambda role: True)
protocol={'Name':'   ','ExtendedName':'keep','Description':'details','ISOLayer':'','Relationship':'','Ports':''}
method={'Name':'Method','AssetType':'Missing.Type','Description':'keep this','Link':''}
def call(path,data,fn,*args):
    captured={}
    def render(catalog,error,**kwargs):
        captured.update(error=error,**kwargs)
        return 'error'
    with app.test_request_context(path,method='POST',data=data), patch.object(s,'current_user',user), patch.object(s,'_render_proposal_error',side_effect=render):
        result=fn.__wrapped__(*args)
    return result,captured
def test_suggestion_validation_and_review():
    with app.app_context():
        for model in (AssetTypes, Protocols, MethodologyCatalogue, AssetTypeSuggestion, CatalogSuggestionReservation, CatalogRevision, ThreatCatalogue, ToolCatalogue, MacmChecks, Capec, CapecThreatRel, CapecToolRel, PentestPhases, ToolPhaseRel):
            model.__table__.create(db.engine,checkfirst=True)
        db.session.add(AssetTypes(AssetTypeID=1,Name='Service.App'))
        db.session.commit()
        result, info=call('/submit',protocol,s.submit_catalog_suggestion,'protocols')
        assert result[1]==400 and info['form'].Name.errors and info['form'].ExtendedName.data=='keep'
        result, info=call('/submit',method,s.submit_catalog_suggestion,'methodologies')
        assert result[1]==400 and info['form'].AssetType.errors and info['form'].Description.data=='keep this'
        assert AssetTypeSuggestion.query.count()==0
        data={**method,'AssetType':'Service.App'}
        result, info=call('/submit',data,s.submit_catalog_suggestion,'methodologies')
        proposal=AssetTypeSuggestion.query.one()
        assert proposal.payload['AssetType']=='Service.App' and proposal.status=='pending'
        review={f'review-{proposal.id}-{k}':v for k,v in method.items()}
        result, info=call('/review',review,s.review_catalog_suggestion,'methodologies',proposal.id,'approve')
        assert result[1]==400 and info['approval_form'].AssetType.errors and info['approval_form'].Description.data=='keep this'
        assert AssetTypeSuggestion.query.one().status=='pending' and MethodologyCatalogue.query.count()==0
        review[f'review-{proposal.id}-AssetType']='Service.App'
        result, info=call('/review',review,s.review_catalog_suggestion,'methodologies',proposal.id,'approve')
        assert MethodologyCatalogue.query.one().AssetType=='Service.App' and AssetTypeSuggestion.query.one().status=='approved'
        capec = Capec()
        capec.Capec_ID = 101
        capec.Name = 'Pattern'
        capec.External_References = []
        db.session.add(capec)
        db.session.add(PentestPhases(PhaseID=9, PhaseName='Phase'))
        db.session.commit()
        invalid_tool = {field: '' for field in s.CATALOGS['tools'].fields}
        invalid_tool.update(Name='Invalid', CapecID=['9999'], IsExecutable='false')
        result, info = call('/submit', invalid_tool, s.submit_catalog_suggestion, 'tools')
        assert result[1] == 400 and info['form'].CapecID.errors
        assert s.pending_suggestions('tools').count() == 0
        s._check_name(s.CATALOGS['threat-catalog'], {'Threat': 'Repeated'}, [SimpleNamespace(Threat='Repeated')])
        for catalog in ('threat-catalog', 'tools', 'macm-checks'):
            spec = s.CATALOGS[catalog]
            data = {field: ([] if field in s.REFERENCE_LIST_FIELDS else '') for field in spec.fields}
            data[spec.title] = 'Example '+catalog
            if catalog == 'threat-catalog':
                data['CapecIDs'] = ['101']
                data['Asset'] = 'Service.App'
            if catalog == 'tools':
                data.update(CapecID=['101'], PhaseID=['9'], AllowedReportExtensions='[".json"]', IsExecutable='false')
            if catalog == 'macm-checks':
                data.update(Query='MATCH (n) RETURN n', Activated='false')
            result, info = call('/submit', data, s.submit_catalog_suggestion, catalog)
            proposal = s.pending_suggestions(catalog).one()
            if catalog == 'threat-catalog':
                assert proposal.payload['TID'] == 'T1'
            review = {f'review-{proposal.id}-{k}':v for k,v in data.items()}
            result, info = call('/review', review, s.review_catalog_suggestion, catalog, proposal.id, 'approve')
            assert s.catalog_suggestions(catalog).one().status == 'approved', info
            last = CatalogRevision.query.filter_by(Catalog=spec.history).order_by(CatalogRevision.Version.desc()).first()
            if catalog == 'threat-catalog':
                assert CapecThreatRel.query.filter_by(TID='T1', Capec_ID=101).one()
                assert last.Snapshot['CapecThreatRel'][0]['Capec_ID'] == 101
            if catalog == 'tools':
                assert CapecToolRel.query.filter_by(Capec_ID=101).one()
                assert ToolPhaseRel.query.filter_by(PhaseID=9).one()
                assert last.Snapshot['ToolCatalogue'][0]['CapecID'] == ['101']
            if catalog == 'macm-checks':
                assert MacmChecks.query.one().Activated is False
        with app.test_request_context('/'), patch.object(s, 'current_user', user):
            context = s._proposal_context('threat-catalog')
            assert ('Service.App', 'Service.App') in context['proposal_form'].Asset.choices
            assert any(value == '101' for value, label in context['proposal_form'].CapecIDs.choices)
            context = s._proposal_context('tools')
            assert any(value == '9' for value, label in context['proposal_form'].PhaseID.choices)
    
if __name__ == '__main__':
    test_suggestion_validation_and_review()
    print('Suggestion validation and review passed')
