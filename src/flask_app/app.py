from flask import Flask, jsonify
import yaml
from pathlib import Path
import os

def load_config(env: str):
    config_file = Path(__file__).parent.parent.parent / "configs" / f"{env}.yaml"
    with open(config_file, "r") as f:
        return yaml.safe_load(f)

app = Flask(__name__)
env = os.getenv("APP_ENV", "local")
config = load_config(env)

@app.route("/")
def hello():
    return jsonify({"message": f"Hello, Hotstar! Running in {config['app']['environment']} environment."})

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=config["app"]["port"], debug=False)