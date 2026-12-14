import json
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
import traceback
from stix2 import FileSystemStore, FileSystemSource
import os
import pandas as pd
import numpy as np
from datetime import datetime, timezone
from neo4j import Result
import re

from apps.celery_module.tasks import test_celery
from apps.exception.MACMCheckException import MACMCheckException
from apps.my_modules.converter import Converter
from neo4j import GraphDatabase
import sqlalchemy
from sqlalchemy import JSON, inspect, func, text
from sqlalchemy.orm import sessionmaker
from apps.databases.models import App, AssetTypes, CatalogRevision, MacmChecks, MethodologyCatalogue, MethodologyView, PentestPhases, Protocols, Settings, ThreatAgentAttribute, ThreatAgentAttributesCategory, ThreatAgentCategory, ThreatAgentQuestion, ThreatAgentQuestionReplies, ThreatAgentReply, ThreatAgentReplyCategory, ThreatCatalogue, Capec, CapecThreatRel, ThreatModel, ToolCatalogue, CapecToolRel, Macm, AttackView, Attack, MacmUser, ToolPhaseRel, ThreatAgentRiskScores, StrideImpactRecord, RiskRecord
from apps.databases.types import ExternalReferencesType
from flask_login import current_user
from apps.config import Config
from apps import db
from flask import g

from apps.notifications.notify import create_notification, create_send_notification, send_notification


class AttackPatternUtils:
	
	converter = Converter()
	
	def __init__(self):
		self.base_path = Config.DBS_PATH
		self.stix_path = f"{self.base_path}/capec_stix"
		self.attack_pattern_path = f'{self.stix_path}/attack-pattern'
		self.fs = FileSystemStore(stix_dir=self.stix_path, bundlify=False)
		self.fs_source = FileSystemSource(stix_dir=self.stix_path)
		# self.attack_pattern_df = self.load_attack_patterns()

	def load_attack_patterns(self):
		print("\nLoading attack patterns...\n")
		attack_pattern_list = []
		for attack_pattern in [x.removesuffix(".json") for x in os.listdir(self.attack_pattern_path)]:
			ap = self.fs.get(attack_pattern)
			attack_pattern_list.append(ap)
		attack_pattern_df = pd.DataFrame(attack_pattern_list)
		
		# replace NaN with None
		attack_pattern_df.replace(np.nan, None, inplace=True)
		
		# replace stix ids with capec ids
		attack_pattern_df.set_index('id', inplace=True)
		attack_pattern_df = self.converter.convert_ids_to_capec_ids(attack_pattern_df)
		# attack_pattern_df.set_index('capec_id', inplace=True)

		# drop columns
		attack_pattern_df.drop(['x_capec_parent_of_refs', 'x_capec_child_of_refs', 'type', 'revoked'], axis=1, inplace=True)

		# remove html header from x_capec_execution_flow
		# Pandas represents missing STIX fields as NaN (a float), which cannot be
		# passed to re.sub.  Only clean actual text values and keep missing data
		# as None.
		attack_pattern_df['x_capec_execution_flow'] = attack_pattern_df['x_capec_execution_flow'].apply(
			lambda x: re.sub(r'<h2>(.*?)</h2>', r'', x) if isinstance(x, str) else None
		)

		for column in ['description', 'x_capec_extended_description', 'x_capec_example_instances', 'x_capec_resources_required']:
			attack_pattern_df[column] = attack_pattern_df[column].apply(lambda x: self.converter.sub_string(x))
		
		# prettier column names
		attack_pattern_df = self.converter.convert_column_names(attack_pattern_df)
		attack_pattern_df.rename(columns={
			'Capec_Id': 'Capec_ID',
			'Capec_Children_Id': 'Capec_Children_ID',
			'Capec_Parents_Id': 'Capec_Parents_ID',
		}, inplace=True)
		return attack_pattern_df

class ThreatCatalogUtils:
	
	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_threat_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading threat catalogue...\n")
		df = pd.read_excel(file_path, sheet_name="Threat Components", header=0)
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		# df = df.astype('str')
		columns_to_convert = ['EasyOfDiscovery', 'EasyOfExploit', 'Awareness', 'IntrusionDetection', 'LossOfConfidentiality', 'LossOfIntegrity', 'LossOfAvailability', 'LossOfAccountability']
		# Keep database nulls as null while normalizing text cells.
		for column in df.columns:
			if column not in columns_to_convert:
				df[column] = df[column].apply(
					lambda value: None if value is None or pd.isna(value) else str(value)
				)
		columns_to_convert = ['CapecMeta', 'CapecStandard', 'CapecDetailed']
		for column in columns_to_convert:
			df[column] = df[column].apply(lambda x: self.converter.string_to_list(x))
		return df

class ToolCatalogUtils:

	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_tools_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading tools catalog...\n")
		df = pd.read_excel(file_path, sheet_name="Tools", header=0)
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		# Excel exports store list-valued cells as JSON strings.
		for column in ('AllowedReportExtensions', 'CapecID', 'PhaseID'):
			df[column] = df[column].apply(
				lambda value: self.converter.json_to_dict(value)
				if isinstance(value, str) and value.strip().startswith('[') else value
			)
		df['AllowedReportExtensions'] = df['AllowedReportExtensions'].apply(lambda x: self.converter.string_to_list(x))
		df['CapecID'] = df['CapecID'].apply(lambda x: self.converter.string_to_list(x))
		df['PhaseID'] = df['PhaseID'].apply(lambda x: self.converter.string_to_int_list(x))
		return df

	def load_pentest_phases(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading pentest phases...\n")
		df = pd.read_excel(file_path, sheet_name="Pentest Phases", header=0)
		df.replace(np.nan, None, inplace=True)
		df['PhaseID'] = df['PhaseID'].apply(lambda x: int(x) if x is not None and not pd.isna(x) else None)
		df['IsSubPhaseOf'] = df['IsSubPhaseOf'].apply(lambda x: int(x) if x is not None and not pd.isna(x) else None)
		print(df)
		return df

class AssetTypesCatalogUtils:

	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_asset_types_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading Asset Types catalog...\n")
		df = pd.read_excel(file_path, sheet_name="AssetTypes", header=0)
		df.rename(columns={'ID': 'AssetTypeID', 'Primary Label': 'PrimaryLabel', 'Secondary Label': 'SecondaryLabel'}, inplace=True)
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		return df

class ProtocolsCatalogUtils:

	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_protocols_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading Protocols catalog...\n")
		df = pd.read_excel(file_path, sheet_name="Protocols", header=0)
		df.rename(columns={'Extended Name': 'ExtendedName', 'Layer': 'ISOLayer'}, inplace=True)
		# df['Ports'] = df['Ports'].apply(lambda x: self.converter.string_to_int_list(x))
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		return df
	
class MethodologyCatalogUtils:

	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_methodology_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading methodology catalog...\n")
		df = pd.read_excel(file_path, sheet_name="Methodologies", header=0)
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		return df

class MACMCheckCatalogUtils:

	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_macm_checks_catalog(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading MACM Checks catalog...\n")
		df = pd.read_excel(file_path, sheet_name="MACMChecks", header=0)
		df.replace(np.nan, None, inplace=True) # replace NaN with None
		return df

class MacmUtils:

	converter = Converter()

	def __init__(self):
		self.URI_NEO4J  = os.getenv('URI_NEO4J'     , None)
		self.USER_NEO4J = os.getenv('USER_NEO4J'    , None)
		self.PASS_NEO4J = os.getenv('PASS_NEO4J'    , None)

		self.driver = GraphDatabase.driver(self.URI_NEO4J, auth=(self.USER_NEO4J, self.PASS_NEO4J), initial_retry_delay=10)
		# self.driver.verify_connectivity()

	def clear_database(self, database):
		self.driver.execute_query("MATCH (n) DETACH DELETE n", database_=database)

	def create_database(self, database):
		self.driver.execute_query(f"CREATE DATABASE `{database}`")
	
	def delete_database(self, database):
		self.driver.execute_query(f"DROP DATABASE `{database}`")

	def make_query(self, query, database='macm'):
		try:
			output = self.driver.execute_query(query, database_=database, result_transformer_=Result.to_df)
			return output
		except Exception as error:
			print(f"Error executing query {query}: {error}")
			return None

	def check_database_exists(self, database):
		try:
			output = self.driver.execute_query(f"SHOW DATABASE {database}", result_transformer_=Result.to_df)
			if output.empty:
				print(f"Database {database} does not exist.")
				return False
			return True
		except Exception as error:
			print(f"Error checking if database {database} exists: {error}")
			return False

	def get_greatest_component_id(self, database='macm'):
		query = "MATCH (asset) RETURN max(toInteger(asset.component_id)) as max_id"
		max_id = self.driver.execute_query(query, database_=database, result_transformer_=Result.to_df).iloc[0]['max_id']
		return max_id if max_id is not None else 0
	
	def get_number_of_nodes_and_edges(self, database='macm'):
		query_nodes = "MATCH (n) RETURN count(n) as number_of_nodes"
		query_edges = "MATCH ()-[r]->() RETURN count(r) as number_of_edges"
		number_of_nodes = self.driver.execute_query(query_nodes, database_=database, result_transformer_=Result.to_df).iloc[0]['number_of_nodes']
		number_of_edges = self.driver.execute_query(query_edges, database_=database, result_transformer_=Result.to_df).iloc[0]['number_of_edges']
		return number_of_nodes, number_of_edges

	def get_macm_info(self, database='macm'):
		app = App.query.filter_by(AppID=database).with_entities(App.AppID, App.Name).first()
		maxID = self.get_greatest_component_id(database)
		return app.AppID, app.Name, maxID

	def read_macm(self, database='macm'):
		macm_df: pd.DataFrame = self.driver.execute_query("MATCH (asset) RETURN asset.component_id, asset.name, asset.type, asset.app_id, asset.parameters, labels(asset)", database_=database, result_transformer_=Result.to_df)
		macm_df.rename(columns={'asset.component_id': 'Component_ID', 'asset.name': 'Name', 'asset.type': 'Type', 'asset.app_id': 'App_ID', 'asset.parameters': 'Parameters', 'labels(asset)': 'Labels'}, inplace=True)
		macm_df['Parameters'] = macm_df['Parameters'].apply(self.converter.json_to_dict)
		return macm_df

	def upload_macm(self, query, app_name, database='macm'):
		try:
			self.clear_database(database)
		except:
			print(f"Database {database} does not exist: creating it...")
			self.create_database(database)
		# self.driver.execute_query("CREATE CONSTRAINT key IF NOT EXISTS FOR (asset:service) REQUIRE asset.component_id IS UNIQUE", database_=database)
		self.load_macm_constraints(database)
		try:
			self.driver.execute_query(query, database_=database)
		except Exception as error:
			print(f"Error uploading MACM: {error}")
			self.delete_database(database)
			raise MACMCheckException(f"{error}")
		Utils().upload_databases('Macm', neo4j_db=database, app_name=app_name)

	def upload_docker_compose(self, dockerComposeContent):
		return self.converter.docker_compose_2_MACM(dockerComposeContent)

	def load_macm_constraints(self, database='macm'):
		try:
			for constraint in MacmChecks.query.where(MacmChecks.Activated==True).with_entities(MacmChecks.Query).all():
				self.driver.execute_query(constraint.Query, database_=database)
		except Exception as error:
			print(f"Error loading MACM constraints: {error}")
			raise error

	def update_macm(self, query, database='macm'):
		try:
			with self.driver.session(database=database) as neo4j_session:
				with neo4j_session.begin_transaction() as transaction:
					for query in query.split(';'):
						transaction.run(query)
					transaction.commit()
					transaction.close()
			# self.delete_macm(database, delete_neo4j=False)
			Utils().upload_databases('Macm', neo4j_db=database)
		except Exception as error:
			print(f"Error updating MACM: {error}")
			raise error

	def delete_macm_component(self, database, component_id):
		try:
			Macm.query.filter_by(App_ID=database, Component_ID=component_id).delete()
			Attack.query.filter_by(AppID=database, ComponentID=component_id).delete()
			self.driver.execute_query(f"MATCH (asset {{component_id: '{component_id}'}}) DETACH DELETE asset", database_=database)
			db.session.commit()
			return True
		except Exception as error:
			print(f"Error deleting component {component_id} from MACM {database}")
			print(error)
			return False

	def rename_macm(self, app_id, new_name):
		try:
			if MacmUser.query.filter_by(AppID=app_id, UserID=current_user.id, IsOwner=True).first() is None:
				app_name = App.query.filter_by(AppID=app_id).with_entities(App.Name).first()[0]
				raise Exception(f"User {current_user.username} is not the owner of MACM {app_name}")
			if new_name.strip() == '':
				raise Exception("New name cannot be empty")
			App.query.filter_by(AppID=app_id).update({'Name': new_name})
			db.session.commit()
			return True
		except Exception as error:
			print(f"Error renaming MACM {app_id} to {new_name}:\n {error}")
			raise error

	def delete_macm(self, app_id, delete_neo4j=True):
		try:
			user = g.api_user if hasattr(g, 'api_user') else current_user
			if MacmUser.query.filter_by(AppID=app_id, UserID=user.id, IsOwner=True).first() is None:
				app_name = App.query.filter_by(AppID=app_id).with_entities(App.Name).first()[0]
				raise Exception(f"User {user.username} is not the owner of MACM {app_name}")
			App.query.filter_by(AppID=app_id).delete()
			Macm.query.filter_by(App_ID=app_id).delete()
			MacmUser.query.filter_by(AppID=app_id).delete()
			Attack.query.filter_by(AppID=app_id).delete()
			if delete_neo4j:
				self.delete_database(app_id)
			db.session.commit()
			return True
		except Exception as error:
			print(f"Error deleting MACM {app_id}:\n {error}")
			traceback.print_exc()
			raise error
	
	def share_macm(self, app_id, users):
		try:
			owner = MacmUser.query.filter_by(AppID=app_id, IsOwner=True).with_entities(MacmUser.UserID).first()[0]
			app_name = App.query.filter_by(AppID=app_id).with_entities(App.Name).first()[0]
			if owner is not current_user.id:
				raise Exception(f"User {current_user.username} is not the owner of MACM {app_name}")
			current_users = MacmUser.query.filter_by(AppID=app_id).where(MacmUser.UserID != current_user.id).all()
			print(users)
			if users is None or users == '':
				users = []
			else:
				users = self.converter.string_to_int_list(users)
			for user in current_users:
				if user.UserID not in users:
					MacmUser.query.filter_by(AppID=app_id, UserID=user.UserID).delete()
			for user in users:
				if MacmUser.query.filter_by(AppID=app_id, UserID=user).first() is None:
					macm_user = MacmUser(AppID=app_id, AppName=app_name, UserID=user, IsOwner=False)
					db.session.add(macm_user)
			db.session.commit()
			for user in users:
				if user != current_user.id:
					create_send_notification(f"MACM '{app_name}' shared with you", f"User '{current_user.username}' has shared the MACM '{app_name}' with you.", links={"Go to MACM":"/macm"}, user_id=user)
			return True
		except Exception as error:
			raise error

	def unshare_macm(self, app_id, user_id):
		try:
			owner = MacmUser.query.filter_by(AppID=app_id, IsOwner=True).with_entities(MacmUser.UserID).first()[0]
			app_name = App.query.filter_by(AppID=app_id).with_entities(App.Name).first()[0]
			if owner is current_user.id:
				raise Exception(f"User {current_user.username} is the owner of MACM {app_name}")
			MacmUser.query.filter_by(AppID=app_id, UserID=user_id).delete()
			db.session.commit()
			return True
		except Exception as error:
			print(f"Error unsharing MACM {app_id} with user {user_id}:\n {error}")
			raise error

	def tool_asset_type_rel(self, database='macm'):
		queries = ToolCatalogue.query.with_entities(ToolCatalogue.ToolID, ToolCatalogue.CypherQuery).all()
		tool_asset_type_df = pd.DataFrame(columns=['ToolID', 'ComponentID', 'Parameters'])
		for query in queries:
			if query.CypherQuery is not None:
				components = self.driver.execute_query(query.CypherQuery, database_=database).records
				for component in components:
					if 'parameters' in component.keys():
						parameters = component['parameters']
					else:
						parameters = None
					components_to_add = pd.DataFrame({'ToolID': query.ToolID, 'ComponentID': component['component_id'], 'Parameters': parameters}, index=[0])
					tool_asset_type_df = pd.concat([tool_asset_type_df, components_to_add], ignore_index=True)
		tool_asset_type_df.drop_duplicates(inplace=True)
		tool_asset_type_df['Parameters'] = tool_asset_type_df['Parameters'].apply(self.converter.json_to_dict)
		return tool_asset_type_df

	def add_extra_components(self, database='macm'):
		try:
			query = "MATCH (asset:JetRacer) RETURN asset.component_id AS component_id"
			output = self.make_query(query, database)
			return output
		except Exception as error:
			print(f"Error adding extra components to MACM {database}:\n {error}")
			raise error

class Utils:

	def __init__(self):
		self.attack_pattern_utils = AttackPatternUtils()
		self.threat_catalog_utils = ThreatCatalogUtils()
		self.tool_catalog_utils = ToolCatalogUtils()
		self.macm_utils = MacmUtils()
		self.methodology_catalog_utils = MethodologyCatalogUtils()
		self.macm_check_catalog_utils = MACMCheckCatalogUtils()
		self.risk_analysis_catalog_utils = RiskAnalysisCatalogUtils()
		self.asset_types_catalog_utils = AssetTypesCatalogUtils()
		self.protocols_catalog_utils = ProtocolsCatalogUtils()
		self.engine = sqlalchemy.create_engine(Config.SQLALCHEMY_DATABASE_URI)

	# Explicit projections: exporting a catalogue must not expose unrelated fields.
	@staticmethod
	def _catalog_workbook_specs():
		# sheet, model, (Excel column, ORM attribute), table style, column widths
		return (
			('Threat Components', ThreatCatalogue, (
				('TID', 'TID'), ('Asset', 'Asset'), ('Threat', 'Threat'),
				('Description', 'Description'), ('STRIDE', 'STRIDE'), ('Compromised', 'Compromised'),
				('PreC', 'PreC'), ('PreI', 'PreI'), ('PreA', 'PreA'), ('PreCondition', 'PreCondition'),
				('PostC', 'PostC'), ('PostI', 'PostI'), ('PostA', 'PostA'), ('PostCondition', 'PostCondition'),
				('CapecMeta', None), ('CapecStandard', None), ('CapecDetailed', None),
				('Commento', 'Commento'), ('EasyOfDiscovery', 'EasyOfDiscovery'), ('EasyOfExploit', 'EasyOfExploit'),
				('Awareness', 'Awareness'), ('IntrusionDetection', 'IntrusionDetection'),
				('LossOfConfidentiality', 'LossOfConfidentiality'), ('LossOfIntegrity', 'LossOfIntegrity'),
				('LossOfAvailability', 'LossOfAvailability'), ('LossOfAccountability', 'LossOfAccountability'),
			), 'TableStyleMedium2', (11, 19, 27, 50, 11, 20, 11, 11, 11, 11, 15, 11, 11, 15, 16, 16, 16, 38, 19, 17, 15, 21, 25, 26, 24, 25)),
			('Methodologies', MethodologyCatalogue, (
				('MID', 'MID'), ('Name', 'Name'), ('AssetType', 'AssetType'),
				('Description', 'Description'), ('Link', 'Link'),
			), 'TableStyleMedium9', (12, 38, 18, 35, 44)),
			('MACMChecks', MacmChecks, (
				('ID', 'ID'), ('Name', 'Name'), ('Description', 'Description'),
				('Query', 'Query'), ('Activated', 'Activated'),
			), 'TableStyleMedium14', (12, 26, 49, 65, 14)),
			('AssetTypes', AssetTypes, (
				('ID', 'AssetTypeID'), ('Primary Label', 'PrimaryLabel'), ('Secondary Label', 'SecondaryLabel'),
				('Name', 'Name'), ('Description', 'Description'), ('Color', 'Color'), ('Ports', 'Ports'),
			), 'TableStyleMedium3', (11, 14, 16, 26, 104, 13, 17)),
			('Tools', ToolCatalogue, (
				('ToolID', 'ToolID'), ('Name', 'Name'), ('CapecID', 'CapecID'), ('CypherQuery', 'CypherQuery'),
				('Command', 'Command'), ('Description', 'Description'), ('PhaseID', 'PhaseID'),
				('IsExecutable', 'IsExecutable'), ('ReportParser', 'ReportParser'),
				('AllowedReportExtensions', 'AllowedReportExtensions'),
			), 'TableStyleMedium9', (11, 24, 24, 60, 50, 45, 24, 16, 45, 32)),
			('Pentest Phases', PentestPhases, (
				('PhaseID', 'PhaseID'), ('PhaseName', 'PhaseName'), ('IsSubPhaseOf', 'IsSubPhaseOf'),
			), 'TableStyleMedium9', (11, 33, 14)),
			('ThreatAgentQuestions', ThreatAgentQuestion, (
				('ID', 'ID'), ('Question', 'Question'), ('Qid', 'Qid'), ('Replies', None),
			), None, (11, 81, 15, 18)),
			('ThreatAgentReply', ThreatAgentReply, (
				('ID', 'ID'), ('Reply', 'Reply'), ('Multiple', 'Multiple'), ('Details', 'Details'),
			), None, (11, 33, 13, 79)),
			('ThreatAgentCategory', ThreatAgentCategory, (
				('ID', 'ID'), ('Category', 'Category'), ('Description', 'Description'),
				('CommonAction', 'CommonAction'), ('Reply', None), ('Attribute', None),
			), None, (9, 27, 40, 39, 32, 30)),
			('ThreatAgentAttribute', ThreatAgentAttribute, (
				('ID', 'ID'), ('Attribute', 'Attribute'), ('AttributeValue', 'AttributeValue'),
				('Description', 'Description'), ('Score', 'Score'),
			), None, (11, 14, 14, 67, 11)),
			('Protocols', Protocols, (
				('ProtocolID', 'ProtocolID'), ('Name', 'Name'), ('Extended Name', 'ExtendedName'),
				('Description', 'Description'), ('Layer', 'ISOLayer'), ('Relationship', 'Relationship'),
				('Ports', 'Ports'),
			), 'TableStyleMedium7', (13, 51, 26, 56, 36, 32, 11)),
		)

	@staticmethod
	def _catalog_workbook_links():
		return {
			'ThreatAgentQuestions': {
				'Replies': (ThreatAgentQuestionReplies, 'Question_id', 'Reply_id', ThreatAgentReply),
			},
			'ThreatAgentCategory': {
				'Reply': (ThreatAgentReplyCategory, 'Category_id', 'Reply_id', ThreatAgentReply),
				'Attribute': (ThreatAgentAttributesCategory, 'Category_id', 'Attribute_id', ThreatAgentAttribute),
			},
		}

	@staticmethod
	def _catalog_workbook_add_sheet(workbook, name, headers, rows, style, widths):
		sheet = workbook.create_sheet(name)
		sheet.append(headers)
		for index, width in enumerate(widths, 1):
			sheet.column_dimensions[get_column_letter(index)].width = width
		sheet.freeze_panes = 'A2'
		wrap = {i for i, header in enumerate(headers, 1)
		        if header in ('Description', 'Details', 'Question', 'Query', 'CommonAction')}
		for row_number, values in enumerate(rows, 2):
			sheet.append(values)
			for cell in sheet[row_number]:
				if isinstance(cell.value, str):
					cell.data_type = 's'
					if cell.column in [i for i, header in enumerate(headers, 1)
					                   if header in ('Description', 'Details', 'Question', 'Query', 'CommonAction')]:
						cell.alignment = Alignment(vertical='top', wrap_text=True)
		if style and sheet.max_row > 1:
			table = Table(displayName=f'Catalogue_{len(workbook.worksheets)}', ref=sheet.dimensions)
			table.tableStyleInfo = TableStyleInfo(name=style, showRowStripes=True)
			sheet.add_table(table)
		else:
			sheet.auto_filter.ref = sheet.dimensions
			for cell in sheet[1]:
				cell.font = Font(bold=True, color='FFFFFF')
				cell.fill = PatternFill(fill_type='solid', fgColor='36566F')

	def export_catalog_workbook(self):
		workbook = Workbook()
		workbook.remove(workbook.active)
		relations = self._catalog_workbook_links()
		for name, model, cols, style, widths in self._catalog_workbook_specs():
			attributes = [attr for _, attr in cols if attr is not None]
			projection = [getattr(model, attr) for attr in attributes]
			by_header = {}
			for header, (rel, source, target, _) in relations.get(name, {}).items():
				source_col, target_col = getattr(rel, source), getattr(rel, target)
				groups = {}
				for a, b in db.session.query(source_col, target_col).order_by(source_col, target_col):
					if b is not None:
						groups.setdefault(a, []).append(b)
				by_header[header] = groups
			if name == 'Threat Components':
				for header, abstraction in (
					('CapecMeta', 'Meta'),
					('CapecStandard', 'Standard'),
					('CapecDetailed', 'Detailed'),
				):
					groups = {}
					capec_rows = (
						db.session.query(CapecThreatRel.TID, Capec.Capec_ID)
						.join(Capec, Capec.Capec_ID == CapecThreatRel.Capec_ID)
						.filter(Capec.Abstraction == abstraction)
						.order_by(CapecThreatRel.TID, Capec.Capec_ID)
					)
					for tid, capec_id in capec_rows:
						groups.setdefault(tid, []).append(capec_id)
					by_header[header] = groups

			def rows():
				for row in db.session.query(*projection).order_by(projection[0]):
					values = dict(zip(attributes, row))
					yield [
						(json.dumps(values[attr], ensure_ascii=False) if isinstance(values[attr], (dict, list)) else values[attr]) if attr is not None else
						', '.join(map(str, by_header[h].get(row[0], []))) or None
						for h, attr in cols
					]

			self._catalog_workbook_add_sheet(workbook, name, [h for h, _ in cols], rows(), style, widths)

		buffer = BytesIO()
		workbook.save(buffer)
		buffer.seek(0)
		return buffer

	def save_dataframe_to_database(self, df: pd.DataFrame, mapper, replace=True):
		print(f"\nLoading dataframe {mapper.__name__} to database...\n")
		Session = sessionmaker(bind=self.engine)
		session = Session()
		if inspect(self.engine).has_table(mapper.__tablename__):
			if replace:
				if self.engine.name != 'sqlite':
					session.execute(text(f"SET FOREIGN_KEY_CHECKS=0"))
					session.commit()
				# mapper.__table__.drop(self.engine)
				session.query(mapper).delete()
				session.commit()
				if self.engine.name != 'sqlite':
					session.execute(text(f"SET FOREIGN_KEY_CHECKS=1"))
					session.commit()
		mapper.metadata.create_all(self.engine)
		records = [
			{
				k: (None if (v is None or (not isinstance(v, (list, tuple, dict, set)) and pd.isna(v))) else v)
				for k, v in row.items()
			}
			for row in df.to_dict(orient="records")
		]
		session.bulk_insert_mappings(mapper, records, render_nulls=False)
		session.commit()
		session.close()

	def load_capec_threat_relations(self, df: pd.DataFrame):
		print("\nExtracting Capec-ThreatCatalog relations to database...\n")
		relations_df = pd.DataFrame(columns=['Capec_ID', 'TID'])
		for _, threat in df.iterrows():
			capecs = (threat['CapecMeta'] if isinstance(threat.get('CapecMeta'), list) else []) + \
			         (threat['CapecStandard'] if isinstance(threat.get('CapecStandard'), list) else []) + \
			         (threat['CapecDetailed'] if isinstance(threat.get('CapecDetailed'), list) else [])
			for capec in capecs:
				if capec is not None and capec != 'None':
					relations_df.loc[len(relations_df)] = {'Capec_ID': int(capec), 'TID': threat['TID']}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df

	def load_capec_tool_relations(self, df: pd.DataFrame):
		print("\nExtracting Capec-ToolCatalog relations to database...\n")
		relations_df = pd.DataFrame(columns=['Capec_ID', 'ToolID'])
		for _, tool in df.iterrows():
			capec_id = tool.get('CapecID') if hasattr(tool, 'get') else tool['CapecID']
			if capec_id is not None and isinstance(capec_id, (list, tuple)):
				for capec in capec_id:
					if capec is not None and capec != 'None':
						relations_df.loc[len(relations_df)] = {'Capec_ID': int(capec), 'ToolID': tool['ToolID']}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df
	
	def laod_tool_phases_relations(self, df: pd.DataFrame):
		print("\nExtracting ToolCatalog-PentestPhases relations to database...\n")
		relations_df = pd.DataFrame(columns=['ToolID', 'PhaseID'])
		for _, tool in df.iterrows():
			phase_id = tool.get('PhaseID') if hasattr(tool, 'get') else tool['PhaseID']
			if phase_id is not None and isinstance(phase_id, (list, tuple)):
				for phase in phase_id:
					if phase is not None:
						relations_df.loc[len(relations_df)] = {'ToolID': tool['ToolID'], 'PhaseID': int(phase)}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df
	
	def load_threat_agent_quesions_replies(self, df: pd.DataFrame):
		print("\nExtracting ThreatAgentQuestions-ThreatAgentReply relations to database...\n")
		relations_df = pd.DataFrame(columns=['Question_id', 'Reply_id'])
		for _, question in df.iterrows():
			for reply in question['Replies']:
				relations_df.loc[len(relations_df)] = {'Question_id': question['ID'], 'Reply_id': reply}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df
	
	def load_threat_agent_category_attributes(self, df: pd.DataFrame):
		print("\nExtracting ThreatAgentCategory-ThreatAgentAttribute relations to database...\n")
		relations_df = pd.DataFrame(columns=['Category_id', 'Attribute_id'])
		for _, category in df.iterrows():
			for attribute in category['Attribute']:
				relations_df.loc[len(relations_df)] = {'Category_id': category['ID'], 'Attribute_id': attribute}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df
	
	def load_threat_agent_reply_categories(self, df: pd.DataFrame):
		print("\nExtracting ThreatAgentReply-ThreatAgentCategory relations to database...\n")
		relations_df = pd.DataFrame(columns=['Reply_id', 'Category_id'])
		for _, category in df.iterrows():
			for reply in category['Reply']:
				relations_df.loc[len(relations_df)] = {'Reply_id': reply, 'Category_id': category['ID']}
		relations_df.drop_duplicates(inplace=True)
		relations_df.index.name = 'ID'
		return relations_df

	@staticmethod
	def _asset_types_records(frame):
		columns = tuple(column.name for column in AssetTypes.__table__.columns)
		if frame.empty:
			raise ValueError("The AssetTypes sheet is empty; the catalogue was not changed.")
		if 'AssetTypeID' not in frame or 'Name' not in frame:
			raise ValueError("The AssetTypes sheet must contain ID and Name.")

		records, seen = [], set()
		for ordinal, row in enumerate(frame.to_dict(orient='records'), 2):
			raw_id = row['AssetTypeID']
			try:
				id_text = str(raw_id).strip()
				# Excel/pandas can represent integral IDs as floating point values.
				match = re.fullmatch(r'([0-9]+)(?:\.0+)?', id_text)
				if match is None:
					raise ValueError
				key = int(match.group(1))
			except (TypeError, ValueError) as exc:
				raise ValueError(f'AssetTypes row {ordinal}: ID must be an integer.') from exc
			if key < 1 or key > 2 ** 31 - 1 or key in seen:
				raise ValueError(f'AssetTypes row {ordinal}: invalid or duplicate ID {key}.')
			seen.add(key)
			record = {'AssetTypeID': key}
			for column in columns:
				if column == 'AssetTypeID':
					continue
				value = row.get(column)
				if value is None or pd.isna(value):
					value = None
				elif not isinstance(value, str):
					value = str(int(value)) if isinstance(value, (float, np.floating)) and value.is_integer() else str(value)
				record[column] = value
			if not record['Name'] or not record['Name'].strip():
				raise ValueError(f'AssetTypes row {ordinal}: Name is required.')
			records.append(record)
		return sorted(records, key=lambda row: row['AssetTypeID'])

	@staticmethod
	def _catalog_value_is_missing(value):
		if value is None:
			return True
		if isinstance(value, (list, tuple, dict)):
			return False
		try:
			missing = pd.isna(value)
			return bool(missing) if isinstance(missing, (bool, np.bool_)) else False
		except (TypeError, ValueError):
			return False

	@staticmethod
	def _catalog_json_compatible(value):
		if isinstance(value, dict):
			return {key: Utils._catalog_json_compatible(item) for key, item in value.items()}
		if isinstance(value, (list, tuple)):
			return [Utils._catalog_json_compatible(item) for item in value]
		if isinstance(value, np.generic):
			return Utils._catalog_json_compatible(value.item())
		if hasattr(value, 'serialize'):
			return json.loads(value.serialize())
		if isinstance(value, datetime):
			if value.utcoffset() is not None:
				value = value.astimezone(timezone.utc).replace(tzinfo=None)
			return value.isoformat()
		if hasattr(value, 'isoformat'):
			return value.isoformat()
		return value

	@staticmethod
	def _catalog_records(frame, model, keys, allow_empty):
		if frame.empty and not allow_empty:
			raise ValueError(f'The {model.__tablename__} sheet is empty; no data was changed.')
		selected = [c for c in model.__table__.columns
		            if c.name in keys or not c.primary_key]
		required = {c.name for c in selected if not c.nullable}
		if not (required | set(keys)).issubset(frame.columns):
			raise ValueError(f'{model.__tablename__}: required columns are missing.')
		records, seen = [], set()
		for ordinal, row in enumerate(frame.to_dict(orient='records'), 2):
			record = {}
			for column in selected:
				value = row.get(column.name)
				expected = column.type.python_type
				if Utils._catalog_value_is_missing(value) or (expected is not str and isinstance(value, str) and value.strip().lower() in {'nan', 'none', 'null', ''}):
					value = None
				elif isinstance(column.type, ExternalReferencesType):
					if not isinstance(value, (list, tuple)):
						raise ValueError(f'{model.__tablename__} row {ordinal}: invalid external references in {column.name}.')
					value = list(value)
				elif isinstance(column.type, JSON):
					if isinstance(value, str):
						try:
							value = json.loads(value)
						except (json.JSONDecodeError, TypeError):
							pass
					value = Utils._catalog_json_compatible(value)
				elif expected is bool:
					value = {'1': True, '1.0': True, 'true': True,
					         '0': False, '0.0': False, 'false': False}.get(str(value).strip().lower())
					if value is None:
						raise ValueError(f'{model.__tablename__} row {ordinal}: invalid boolean in {column.name}.')
				elif expected is int:
					match = re.fullmatch(r'(-?[0-9]+)(?:\.0+)?', str(value).strip())
					if match is None or not -(2 ** 31) <= int(match.group(1)) < 2 ** 31:
						raise ValueError(f'{model.__tablename__} row {ordinal}: invalid integer in {column.name}.')
					value = int(match.group(1))
				elif expected is datetime:
					if isinstance(value, str):
						try:
							value = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
						except ValueError as exc:
							raise ValueError(f'{model.__tablename__} row {ordinal}: invalid timestamp in {column.name}.') from exc
					elif isinstance(value, pd.Timestamp):
						value = value.to_pydatetime()
					elif not isinstance(value, datetime):
						raise ValueError(f'{model.__tablename__} row {ordinal}: invalid timestamp in {column.name}.')
				elif not isinstance(value, str):
					value = str(int(value)) if isinstance(value, (float, np.floating)) and value.is_integer() else str(value)
				if value is None and column.default is not None and column.default.is_scalar:
					value = column.default.arg
				if not column.nullable and (value is None or isinstance(value, str) and not value.strip()):
					raise ValueError(f'{model.__tablename__} row {ordinal}: {column.name} is required.')
				record[column.name] = value
			key = tuple(record[k] for k in keys)
			if any(x is None or isinstance(x, int) and x < 0 for x in key) or key in seen:
				raise ValueError(f'{model.__tablename__} row {ordinal}: invalid or duplicate key.')
			seen.add(key)
			records.append(record)
		return sorted(records, key=lambda row: tuple(row[k] for k in keys))

	@staticmethod
	def _catalog_history_changes(before, after, groups):
		result = {'added': [], 'updated': [], 'removed': []}
		for model, _, keys, label in groups:
			name = model.__tablename__
			left = {tuple(row[k] for k in keys): row for row in before.get(name, [])}
			right = {tuple(row[k] for k in keys): row for row in after.get(name, [])}

			def entry(row, key):
				return {'id': key[0] if len(key) == 1 else ' / '.join(map(str, key)),
				        'name': row.get(label) if label else name}

			result['added'].extend(entry(right[k], k) for k in sorted(right.keys() - left.keys()))
			result['removed'].extend(entry(left[k], k) for k in sorted(left.keys() - right.keys()))
			result['updated'].extend(
				{**entry(right[k], k), 'fields': [c for c in right[k] if right[k][c] != left[k].get(c)]}
				for k in sorted(right.keys() & left.keys()) if right[k] != left[k]
			)
		return result

	def reload_versioned_catalog(self, catalog, groups, actor=None):
		# Every catalogue replacement uses the same validated, versioned transaction.
		allowed = {'Capec', 'ThreatCatalog', 'ToolCatalog', 'AssetTypesCatalog',
		           'ProtocolsCatalog', 'MethodologyCatalog', 'MACMChecksCatalog',
		           'RiskAnalysisCatalog'}
		if catalog not in allowed:
			raise ValueError('This catalogue does not support versioned replacement.')

		incoming = {}
		for model, frame, keys, _ in groups:
			incoming[model.__tablename__] = (
				self._asset_types_records(frame) if model is AssetTypes else
				self._catalog_records(frame, model, keys, allow_empty=len(keys) > 1)
			)
		# Validate references against the incoming rows when they are part of this
		# replacement, otherwise against the current referenced table.
		for model, _, _, _ in groups:
			for foreign_key in model.__table__.foreign_keys:
				target = foreign_key.column
				if target.table.name in incoming:
					valid = {row[target.name] for row in incoming[target.table.name]}
				else:
					valid = {value for (value,) in db.session.query(target).all()}
				field = foreign_key.parent.name
				if any(row.get(field) is not None and row[field] not in valid
				       for row in incoming[model.__tablename__]):
					raise ValueError(f'{model.__tablename__}: {field} references an unknown {target.name}.')

		if catalog == 'ToolCatalog':
			incoming_tool_ids = {row['ToolID'] for row in incoming[ToolCatalogue.__tablename__]}
			used_tool_ids = {tool_id for (tool_id,) in db.session.query(Attack.ToolID).filter(
				Attack.ToolID.isnot(None)
			).distinct().all()}
			removed_in_use = used_tool_ids - incoming_tool_ids
			if removed_in_use:
				raise ValueError(
					'ToolCatalogue: cannot remove tools referenced by existing attacks: '
					+ ', '.join(map(str, sorted(removed_in_use)))
				)

		try:
			live = {}
			for model, _, keys, _ in groups:
				columns = [getattr(model, c.name) for c in model.__table__.columns
				           if c.name in keys or not c.primary_key]
				query = db.session.query(*columns).order_by(*(getattr(model, k) for k in keys))
				live[model.__tablename__] = [
					self._catalog_history_json_value(dict(zip((column.key for column in columns), row)))
					for row in query.with_for_update()
				]
			incoming_snapshot = {
				name: [self._catalog_history_json_value(row) for row in records]
				for name, records in incoming.items()
			}
			last = db.session.query(CatalogRevision).filter_by(Catalog=catalog).order_by(
				CatalogRevision.Version.desc()
			).with_for_update().first()
			version = last.Version if last else 0

			def record(snapshot, previous, source, who):
				nonlocal version
				version += 1
				db.session.add(CatalogRevision(Catalog=catalog, Version=version, Snapshot=snapshot,
				                               Actor=who, Source=source,
				                               Changes=self._catalog_history_changes(previous, snapshot, groups)))
				db.session.flush()

			if last is None:
				record(live, {}, 'baseline', None)
			elif last.Snapshot != live:
				record(live, last.Snapshot, 'outside_reload', None)
			if live != incoming_snapshot:
				record(incoming_snapshot, live, 'reload', actor)
				objects_by_table = {}
				for model, _, keys, _ in groups:
					objects_by_table[model.__tablename__] = {
						tuple(getattr(obj, key) for key in keys): obj
						for obj in db.session.query(model).with_for_update().all()
					}
				for model, _, keys, _ in reversed(groups):
					table = model.__tablename__
					incoming_keys = {tuple(row[key] for key in keys) for row in incoming[table]}
					for key in objects_by_table[table].keys() - incoming_keys:
						db.session.delete(objects_by_table[table][key])
				db.session.flush()
				for model, _, keys, _ in groups:
					table = model.__tablename__
					objects = objects_by_table[table]
					for row in incoming[table]:
						key = tuple(row[name] for name in keys)
						obj = objects.get(key)
						if obj is None:
							obj = model()
							db.session.add(obj)
							objects[key] = obj
						for name, value in row.items():
							setattr(obj, name, value)
					db.session.flush()
			db.session.commit()
			return version
		except Exception:
			db.session.rollback()
			raise

	@staticmethod
	def _catalog_history_json_value(value):
		if isinstance(value, dict):
			return {key: Utils._catalog_history_json_value(item) for key, item in value.items()}
		if isinstance(value, (list, tuple)):
			return [Utils._catalog_history_json_value(item) for item in value]
		if isinstance(value, np.generic):
			return Utils._catalog_history_json_value(value.item())
		if hasattr(value, 'serialize'):
			return json.loads(value.serialize())
		if isinstance(value, datetime):
			if value.utcoffset() is not None:
				value = value.astimezone(timezone.utc).replace(tzinfo=None)
			return value.isoformat()
		if hasattr(value, 'isoformat'):
			return value.isoformat()
		return value

	def upload_databases(self, database, app_name=None, neo4j_db='macm', catalog_actor=None):
		if database == 'Capec':
			attack_pattern_df = self.attack_pattern_utils.load_attack_patterns()
			capec_threat_relations = pd.DataFrame(
				db.session.query(CapecThreatRel.Capec_ID, CapecThreatRel.TID).all(),
				columns=('Capec_ID', 'TID'),
			)
			capec_tool_relations = pd.DataFrame(
				db.session.query(CapecToolRel.Capec_ID, CapecToolRel.ToolID).all(),
				columns=('Capec_ID', 'ToolID'),
			)
			capec_ids = set(attack_pattern_df['Capec_ID'].dropna().astype(int))
			threat_ids = {tid for (tid,) in db.session.query(ThreatCatalogue.TID).all()}
			tool_ids = {tool_id for (tool_id,) in db.session.query(ToolCatalogue.ToolID).all()}
			capec_threat_relations = capec_threat_relations[
				capec_threat_relations['Capec_ID'].isin(capec_ids)
				& capec_threat_relations['TID'].isin(threat_ids)
			]
			capec_tool_relations = capec_tool_relations[
				capec_tool_relations['Capec_ID'].isin(capec_ids)
				& capec_tool_relations['ToolID'].isin(tool_ids)
			]
			self.reload_versioned_catalog(database, [
				(Capec, attack_pattern_df, ('Capec_ID',), 'Name'),
				(CapecThreatRel, capec_threat_relations, ('Capec_ID', 'TID'), None),
				(CapecToolRel, capec_tool_relations, ('Capec_ID', 'ToolID'), None),
			], catalog_actor)
		elif database == 'ThreatCatalog':
			threat_catalog_df = self.threat_catalog_utils.load_threat_catalog()
			threat_capec_relations = self.load_capec_threat_relations(threat_catalog_df)
			self.reload_versioned_catalog(database, [
				(ThreatCatalogue, threat_catalog_df, ('TID',), 'Threat'),
				(CapecThreatRel, threat_capec_relations, ('Capec_ID', 'TID'), None),
			], catalog_actor)
		elif database == 'ToolCatalog':
			tool_catalog_df = self.tool_catalog_utils.load_tools_catalog()
			pentest_phases_df = self.tool_catalog_utils.load_pentest_phases()
			capec_tool_relations = self.load_capec_tool_relations(tool_catalog_df)
			tool_phases_relations = self.laod_tool_phases_relations(tool_catalog_df)
			self.reload_versioned_catalog(database, [
				(ToolCatalogue, tool_catalog_df, ('ToolID',), 'Name'),
				(PentestPhases, pentest_phases_df, ('PhaseID',), 'PhaseName'),
				(CapecToolRel, capec_tool_relations, ('ToolID', 'Capec_ID'), None),
				(ToolPhaseRel, tool_phases_relations, ('ToolID', 'PhaseID'), None),
			], catalog_actor)
		elif database == 'MethodologyCatalog':
			methodology_catalog_df = self.methodology_catalog_utils.load_methodology_catalog()
			self.reload_versioned_catalog(database, [(MethodologyCatalogue, methodology_catalog_df, ('MID',), 'Name')], catalog_actor)
		elif database == 'MACMChecksCatalog':
			macm_checks_catalog_df = self.macm_check_catalog_utils.load_macm_checks_catalog()
			self.reload_versioned_catalog(database, [(MacmChecks, macm_checks_catalog_df, ('ID',), 'Name')], catalog_actor)
		elif database == 'AssetTypesCatalog':
			asset_types_catalog_df = self.asset_types_catalog_utils.load_asset_types_catalog()
			self.reload_versioned_catalog(database, [(AssetTypes, asset_types_catalog_df, ('AssetTypeID',), 'Name')], catalog_actor)
		elif database == 'ProtocolsCatalog':
			protocols_catalog_df = self.protocols_catalog_utils.load_protocols_catalog()
			self.reload_versioned_catalog(database, [(Protocols, protocols_catalog_df, ('ProtocolID',), 'Name')], catalog_actor)
		elif database == 'RiskAnalysisCatalog':
			threat_agent_category_df = self.risk_analysis_catalog_utils.load_threat_agent_category_df()
			threat_agent_questions_df = self.risk_analysis_catalog_utils.load_threat_agent_questions()
			threat_agent_questions_replies = self.load_threat_agent_quesions_replies(threat_agent_questions_df)
			threat_agent_reply_df = self.risk_analysis_catalog_utils.load_threat_agent_reply()
			threat_agent_attributes_df = self.risk_analysis_catalog_utils.load_threat_agent_attributes()
			threat_agent_category_attributes = self.load_threat_agent_category_attributes(threat_agent_category_df)
			threat_agent_reply_categories = self.load_threat_agent_reply_categories(threat_agent_category_df)
			self.reload_versioned_catalog(database, [
				(ThreatAgentReply, threat_agent_reply_df, ('ID',), 'Reply'),
				(ThreatAgentQuestion, threat_agent_questions_df, ('ID',), 'Question'),
				(ThreatAgentCategory, threat_agent_category_df, ('ID',), 'Category'),
				(ThreatAgentAttribute, threat_agent_attributes_df, ('ID',), 'Attribute'),
				(ThreatAgentQuestionReplies, threat_agent_questions_replies, ('Question_id', 'Reply_id'), None),
				(ThreatAgentAttributesCategory, threat_agent_category_attributes, ('Category_id', 'Attribute_id'), None),
				(ThreatAgentReplyCategory, threat_agent_reply_categories, ('Category_id', 'Reply_id'), None),
			], catalog_actor)
		elif database == 'Macm':
			user = g.api_user if hasattr(g, 'api_user') else current_user
			macm_df = self.macm_utils.read_macm(database=neo4j_db)
			tool_asset_type_df = self.macm_utils.tool_asset_type_rel(database=neo4j_db)
			macm_user_df = pd.DataFrame({'UserID': user.id, 'AppID': neo4j_db, 'IsOwner': True}, index=[0])
			app_df = pd.DataFrame({'AppID': neo4j_db, 'Name': app_name}, index=[0])
			macm_df['App_ID'] = neo4j_db
			tool_asset_type_df['AppID'] = neo4j_db

			# check if components already exist in database
			for component_id in macm_df['Component_ID']:
				if Macm.query.filter_by(App_ID=neo4j_db, Component_ID=component_id).first() is not None:
					macm_df = macm_df[macm_df['Component_ID'] != component_id]
					tool_asset_type_df = tool_asset_type_df[tool_asset_type_df['ComponentID'] != component_id]
					macm_user_df = macm_user_df[macm_user_df['AppID'] != neo4j_db]
			
			if App.query.filter_by(AppID=neo4j_db).first() is None:
				self.save_dataframe_to_database(app_df, App, replace=False)
			self.save_dataframe_to_database(macm_user_df, MacmUser, replace=False)
			self.save_dataframe_to_database(macm_df, Macm, replace=False)
			self.save_dataframe_to_database(tool_asset_type_df, Attack, replace=False)

			AttackView.metadata.create_all(self.engine)
			ThreatModel.metadata.create_all(self.engine)
			MethodologyView.metadata.create_all(self.engine)

	def test_function(self):
		response = {}
		test_celery.delay(current_user.id)
		response['output'] = 'Celery task test_celery invoked'
		return response

class RiskAnalysisCatalogUtils:
	converter = Converter()

	def __init__(self):
		self.base_path = Config.DBS_PATH

	@staticmethod
	def get_catalog_filename():
		from flask import current_app as app
		with app.app_context():
			setting = Settings.query.filter_by(key='catalogs_filename').first()
			return setting.value if setting else None

	@property
	def file_path(self):
		filename = self.get_catalog_filename()
		return f"{self.base_path}/{filename}" if filename else None

	def load_threat_agent_category_df(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading threat agents info...\n")
		df = pd.read_excel(file_path, sheet_name="ThreatAgentCategory", header=0)
		#df.replace(np.nan, None, inplace=True) # replace NaN with None
		df = df.astype('str')
		columns_to_convert = ['Reply', 'Attribute']
		for column in columns_to_convert:
			df[column] = df[column].apply(lambda x: self.converter.string_to_list(x))
		return df

	def load_threat_agent_questions(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading threat questions info...\n")
		df = pd.read_excel(file_path, sheet_name="ThreatAgentQuestions", header=0)
		df = df.astype('str')
		columns_to_convert = ['Replies']
		for column in columns_to_convert:
			df[column] = df[column].apply(lambda x: self.converter.string_to_list(x))
		return df

	def load_threat_agent_reply(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading threat replies info...\n")
		df = pd.read_excel(file_path, sheet_name="ThreatAgentReply", header=0)
		df = df.astype('str')
		return df

	def load_threat_agent_attributes(self):
		file_path = self.file_path
		if not file_path or not os.path.exists(file_path):
			raise FileNotFoundError("Catalog file not found")
		print("\nLoading threat agent attributes info...\n")
		df = pd.read_excel(file_path, sheet_name="ThreatAgentAttribute", header=0)
		df = df.astype('str')
		return df

	def reverse_map_stride(self,input_data):
		# Reverse mapping dictionary
		reverse_stride_mapping = {
			"S": "spoofing",
			"T": "tampering",
			"R": "reputation",
			"I": "informationdisclosure",
			"D": "dos",
			"E": "elevationofprivileges",
			"STRIDE": ["spoofing", "tampering", "reputation", "informationdisclosure", "dos", "elevationofprivileges"],
			"NONE": "None",
		}

		# Normalize input: Handle both single and comma-separated inputs
		if isinstance(input_data, str):
			abbreviations = input_data.strip().upper().split(",")
		else:
			return ["Unknown"]  # If input is not a string

		# Initialize an empty list for the mapped terms
		mapped_terms = []

		for abbr in abbreviations:
			# Handle the "STRIDE" case by extending the list with all STRIDE elements
			term = reverse_stride_mapping.get(abbr.strip(), "Unknown")
			if abbr.strip() == "STRIDE" and isinstance(term, list):
				mapped_terms.extend(term)  # Add all STRIDE elements
			elif term != "Unknown":
				mapped_terms.append(term)  # Add regular mappings

		return mapped_terms

	def map_stride(self,input_data):
		# Reverse mapping dictionary for STRIDE
		reverse_stride_mapping = {
			"S": "Spoofing",
			"T": "Tampering",
			"R": "Repudiation",
			"I": "Information Disclosure",
			"D": "Denial of Service (DoS)",
			"E": "Elevation of Privileges",
			"STRIDE": ["Spoofing", "Tampering", "Repudiation", "Information Disclosure", "Denial of Service (DoS)",
						"Elevation of Privileges"],
			"NONE": "None",
		}

		# Normalize input: Handle both single and comma-separated inputs
		if isinstance(input_data, str):
			abbreviations = input_data.strip().upper().split(",")
		else:
			return "Unknown"  # If input is not a string, return "Unknown"

		# Initialize an empty list for the mapped terms
		mapped_terms = []

		for abbr in abbreviations:
			# Handle the "STRIDE" case by extending the list with all STRIDE elements
			term = reverse_stride_mapping.get(abbr.strip(), "Unknown")
			if abbr.strip() == "STRIDE" and isinstance(term, list):
				mapped_terms.extend(term)  # Add all STRIDE elements
			elif term != "Unknown":
				mapped_terms.append(term)  # Add regular mappings

		# Join the terms into a single string
		return ", ".join(mapped_terms)

	def merge_threat_agent_reply_categories(self,sets):
		"""
		Unisce insiemi di oggetti ThreatAgentReplyCategory evitando duplicati.

		:param sets: Lista di liste di oggetti ThreatAgentReplyCategory
		:return: Lista unita senza duplicati
		"""
		unique_items = {}
		result = []

		for category_set in sets:
			for category in category_set:
				# Crea una chiave unica basata sugli attributi principali
				unique_key = (category.id, category.reply_id, category.category_id)
				if unique_key not in unique_items:
					unique_items[unique_key] = category
					result.append(category)

		return result

	def intersect_threat_agents(self,set1, set2):
		"""
		Restituisce la lista di ThreatAgentReplyCategory comuni tra due insiemi,
		basata esclusivamente sul campo 'category_id'.

		:param set1: Primo insieme di ThreatAgentReplyCategory
		:param set2: Secondo insieme di ThreatAgentReplyCategory
		:return: Lista di ThreatAgentReplyCategory comuni per 'category_id'
		"""
		# Crea un dizionario per il primo set basato su 'category_id'
		set1_dict = {category.Category_id: category for category in set1}

		# Trova le categorie comuni tra set1 e set2 in base a 'category_id'
		common_categories = [
			category for category in set2
			if category.Category_id in set1_dict
		]

		return common_categories

	def remove_duplicates_by_category_id(self,threat_agent_set):
		"""
		Rimuove duplicati da un set basandosi sul campo 'category_id'.

		:param threat_agent_set: Insieme di ThreatAgentReplyCategory
		:return: Set senza duplicati basato su 'category_id'
		"""
		unique_categories = {}

		# Itera sugli oggetti del set
		for category in threat_agent_set:
			# Usa 'category_id' come chiave per mantenere solo un'istanza per ID
			unique_categories[category.Category_id] = category

		# Ritorna i valori unici come un set
		return set(unique_categories.values())

	def wizard_completed(self,appId):

		# Check if the ThreatAgentRiskScore exists for the application
		completed = False
		threat_agent_score = ThreatAgentRiskScores.query.filter_by(AppID=appId).first()
		if threat_agent_score:
			completed = True
		return completed

	def stride_impact_completed(self,appId):
		# Check if the STRIDE impact records exist for the application
		stride_impact_records = StrideImpactRecord.query.filter_by(AppID=appId).all()
		return len(stride_impact_records) > 5

	def get_category(self,value):
		if value < 3.0:
			return "Low"
		elif value < 7.0:
			return "Medium"
		else:
			return "High"

	def calculate_likelihood(self,threat_data):
		likelihood_params = [
			'skill', 'motive', 'opportunity', 'size',
			'ease_of_discovery', 'ease_of_exploit',
			'awareness', 'intrusion_detection'
		]
		sum_values = 0
		count = 0
		for param in likelihood_params:
			val = int(threat_data.get(param, 5))  # default 5
			sum_values += val
			count += 1
		likelihood = sum_values / count if count else 5
		likelihood_category = self.get_category(likelihood)
		return likelihood, likelihood_category

	def calculate_impact(self,threat_data):
		tech_params = [
			'loss_of_confidentiality', 'loss_of_integrity',
			'loss_of_availability', 'loss_of_accountability'
		]
		bus_params = [
			'financialdamage', 'reputationdamage',
			'noncompliance', 'privacyviolation'
		]
		tech_sum = sum(int(threat_data.get(param, 5)) for param in tech_params)
		bus_sum = sum(int(threat_data.get(param, 5)) for param in bus_params)
		technical_impact = tech_sum / len(tech_params)
		business_impact = bus_sum / len(bus_params)
		tech_category = self.get_category(technical_impact)
		bus_category = self.get_category(business_impact)
		return technical_impact, business_impact, tech_category, bus_category

	def calculate_overall_risk(self,likelihood_category, impact_category):
		risk_matrix = {
			"Low": {
				"Low": "Note",
				"Medium": "Low",
				"High": "Medium"
			},
			"Medium": {
				"Low": "Low",
				"Medium": "Medium",
				"High": "High"
			},
			"High": {
				"Low": "Medium",
				"Medium": "High",
				"High": "Critical"
			}
		}
		return risk_matrix.get(likelihood_category, {}).get(impact_category, "Unknown")

	def get_all_threat_ids(self,post_data):
		threat_ids = set()
		for key in post_data.keys():
			if '[' in key and ']' in key:
				threat_id = key.split('[')[0]
				threat_ids.add(threat_id)
		return threat_ids

	def completed_risk_analysis(self,appId):
		try:
			# Calcola le minacce per ciascun componente
			threat_for_each_component = ThreatModel.query.filter_by(AppID=appId).with_entities(
				ThreatModel.Component_ID, func.count(ThreatModel.Component_ID)).group_by(ThreatModel.Component_ID).all()
			threat_for_each_component = self.converter.tuple_list_to_dict(threat_for_each_component)

			# Calcola il numero totale di minacce
			threat_number = ThreatModel.query.filter_by(AppID=appId).count()
		except Exception as e:
			threat_for_each_component = {}
			threat_number = 0

		# Calcolo degli ID dei componenti analizzati
		try:
			analyzed_components = (
				db.session.query(RiskRecord.ComponentID)
				.filter_by(AppID=appId)
				.distinct()
				.all()
			)
			analyzed_component_ids = [c[0] for c in analyzed_components]
		except Exception as e:
			analyzed_component_ids = []

		# Calcola se il passo finale è stato completato (verifica se tutti i componenti hanno almeno un rischio associato)
		components_with_threats = {t.Component_ID for t in ThreatModel.query.filter_by(AppID=appId).all()}
		components_with_risk = {r.ComponentID for r in RiskRecord.query.filter_by(AppID=appId).all()}
		final_step_completed = components_with_threats.issubset(components_with_risk)
		return analyzed_component_ids,final_step_completed
