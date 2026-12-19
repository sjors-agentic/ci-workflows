import json
props = {'id': {'type': 'string', 'description': 'The id'}, 'kind': {'enum': ['a', 'b'], 'description': 'The kind'}, 'label': {'type': 'string', 'description': 'A label'}}
open('schemas/a.schema.json', 'w').write(json.dumps({**json.load(open('tmpl.json')), 'properties': props}, indent=2) + '\n')
