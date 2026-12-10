from . import admin as admin
from . import agent as agent
from .life.life_appointments import install_life_appointments
from .media import plugin as plugin

install_life_appointments(agent.client, agent.config.chat_model)
