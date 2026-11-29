"""Optional embedding worker adapter. No model downloads or private services."""
from opengsdl import providers
def status():
    return {'available':providers.available('gme'),'warm':False,'why':'Configure the gme provider'}
def embed_text(text):
    return providers.request('gme','POST','/embed/text',body={'text':text})
