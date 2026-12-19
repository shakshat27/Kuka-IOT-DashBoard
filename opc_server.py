import os

from flask import Flask, jsonify
from opcua import Client

app = Flask(__name__)

@app.route("/api/axis-positions")
def axis_positions():
    client = Client(os.getenv("OPCUA_URL", "opc.tcp://localhost:4840"))
    client.set_user(os.getenv("OPCUA_USER", ""))
    client.set_password(os.getenv("OPCUA_PASSWORD", ""))
    try:
        client.connect()
        try:
            axis1 = client.get_node("ns=8;s=5001.Robot.Axes.A1.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis1 = None
        try:
            axis2 = client.get_node("ns=8;s=5001.Robot.Axes.A2.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis2 = None
        try:
            axis3 = client.get_node("ns=8;s=5001.Robot.Axes.A3.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis3 = None
        try:
            axis4 = client.get_node("ns=8;s=5001.Robot.Axes.A4.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis4 = None
        try:
            axis5 = client.get_node("ns=8;s=5001.Robot.Axes.A5.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis5 = None
        try:
            axis6 = client.get_node("ns=8;s=5001.Robot.Axes.A6.ParameterSet.ActualPosition").get_value()
        except Exception as e:
            axis6 = None
        try:
            pta1 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA1.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta1 = None
        try:
            pta2 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA2.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta2 = None
        try:
            pta3 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA3.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta3 = None
        try:
            pta4 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA4.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta4 = None
        try:
            pta5 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA5.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta5 = None
        try:
            pta6 = client.get_node("ns=8;s=5001.Robot.PowerTrains.PTA6.Motor_1.ParameterSet.MotorTemperature").get_value()
        except Exception as e:
            pta6 = None
        try:
            uptime = client.get_node("").get_value()
        except Exception as e:
            uptime = None
        return jsonify({
            "A1": axis1,
            "A2": axis2,
            "A3": axis3,
            "A4": axis4,
            "A5": axis5,
            "A6": axis6,
            "PTA1": pta1,
            "PTA2": pta2,
            "PTA3": pta3,
            "PTA4": pta4,
            "PTA5": pta5,
            "PTA6": pta6
        })
    except Exception as err:
        return jsonify({"error": str(err)}), 500
    finally:
        try:
            client.disconnect()
        except Exception:
            pass

@app.route("/api/robot-details")
def robot_details():
    client = Client(os.getenv("OPCUA_URL", "opc.tcp://localhost:4840"))
    client.set_user(os.getenv("OPCUA_USER", ""))
    client.set_password(os.getenv("OPCUA_PASSWORD", ""))
    try:
        client.connect()
        user_level = client.get_node("ns=7;i=19108").get_value()
        manuf = client.get_node("ns=7;i=19093").get_value()
        model = client.get_node("ns=7;i=19095").get_value()
        # Extract text from LocalizedText if needed
        manuf_str = getattr(manuf, 'Text', None) or getattr(manuf, 'text', None) or str(manuf)
        model_str = getattr(model, 'Text', None) or getattr(model, 'text', None) or str(model)
        # Get components as children of the object node
        components_node = client.get_node("ns=7;i=5102")
        component_nodes = components_node.get_children()
        components = []
        for node in component_nodes:
            try:
                # Try to get the DisplayName or BrowseName for each component
                display_name = node.get_display_name().Text if hasattr(node.get_display_name(), 'Text') else str(node.get_display_name())
                components.append(display_name)
            except Exception as e:
                components.append(str(node))
        return jsonify({
            "user_level": user_level,
            "manuf": manuf_str,
            "model": model_str,
            "components": components
        })
    except Exception as err:
        import traceback
        print("[ROBOT DETAILS ERROR]", err)
        traceback.print_exc()
        return jsonify({"error": str(err)}), 500
    finally:
        try:
            client.disconnect()
        except Exception:
            pass

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5005)
