
from flask import Blueprint,Flask, request, jsonify
from flask_cors import CORS
from .database import get_db
from .rentals_routes import REMOVE_REASONS, affects_others, clear_van, on_a_trip
from bson import ObjectId
from datetime import datetime
from flask_jwt_extended import get_jwt_identity, jwt_required

db = get_db()
vans_routes_bp = Blueprint("vans_routes", __name__)
CORS(vans_routes_bp)
van_collection = db["vans"]
user_collection = db["users"]
views_collection = db["views"]

VAN_TYPES = ("simple", "rugged", "luxury")
VAN_FIELDS = ("name", "description", "price", "imageUrl", "type")


# Keeps the fields a host may fill in and checks each one.
# Anything else that was sent, such as another hostId, is dropped.
# Returns (fields, problem): problem is None when everything is fine.
def read_van(data):
    if not isinstance(data, dict):
        return None, "van details are missing"
    van = {key:data[key] for key in VAN_FIELDS if key in data}

    for key in ("name", "description", "imageUrl", "type"):
        if key in van:
            if not isinstance(van[key], str) or not van[key].strip():
                return None, key + " can't be empty"
            van[key] = van[key].strip()

    if "price" in van:
        # the price can come from a text field, "60" is fine
        price = str(van["price"]).strip()
        if not (price.isascii() and price.isdigit() and 1 <= int(price) <= 99999):
            return None, "price has to be a whole number of dollars"
        van["price"] = int(price)
    if "imageUrl" in van and not van["imageUrl"].startswith(("https://", "http://")):
        return None, "imageUrl has to be a full link"
    if "type" in van and van["type"] not in VAN_TYPES:
        return None, "type has to be one of: " + ", ".join(VAN_TYPES)
    return van, None


@vans_routes_bp.route('/api/vans', methods=['GET'])
def all_vans():
    try:
        cursor = van_collection.find({})
        vans_list = []
        for van in cursor:
            van['_id'] = str(van['_id'])
            vans_list.append(van)
        return jsonify({"vans": vans_list}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error fetching vans"}), 500

@vans_routes_bp.route('/api/vans/<van_id>')
def van_by_id(van_id):
    try:
        print("van by id: ",van_id)
        van = van_collection.find_one({'_id':ObjectId(van_id)})

        if not van:
            return jsonify({"error":"van not found"}),404
        
        views_collection.insert_one({
            "van_id":van_id,
            "viewed_at": datetime.utcnow()
        })
        
        van['_id'] = str(van['_id'])
        print(van)
        return jsonify({"van":van}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error fetching van at id" + str(van_id)}), 500


# jwt required 
@vans_routes_bp.route("/api/vans/host")
@jwt_required()
def get_vans_by_host():
    host_id = get_jwt_identity()
    try:
        cursor  = van_collection.find({"hostId":host_id})
        vans_list = []
        for van in cursor:
            van['_id'] = str(van['_id'])
            vans_list.append(van)
        return jsonify({"vans": vans_list}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error fetching vans at hostid 123"}), 500

@vans_routes_bp.route("/api/vans/hostlist")
def get_host_list():
    try:
        hosts = user_collection.find({"isHost":True})
        result = [{"name":item["name"], 
          "_id": str(item["_id"])} 
          for item in list(hosts)]
        sorted_result = sorted(result, key=lambda resu:resu["name"])
        print(sorted_result)
        return jsonify({"msg":"success","result":sorted_result}),200
    except Exception as e:
        print(e)
        return jsonify({"msg":"an error occurred getting host names"}), 500
    
@vans_routes_bp.route("/api/vans/all_hosts")
def get_all_vans_by_hosts():
    try:
        pipeline = [{"$group":{"_id":"$hostId", 
                            "van_count":{"$sum":1},
                            "vans": {
                                "$push": {
                                        "_id":"$_id",
                                        "name":"$name",
                                        "price":"$price",
                                        "type":"$type",
                                        "description":"$description",
                                        "imageUrl":"$imageUrl"
                                    }}
                            }}]
        
        result = list(van_collection.aggregate(pipeline))
        for res in result:
            res["_id"] = str(res["_id"])
            for van in res["vans"]:
                van["_id"] = str(van["_id"])
        
        return jsonify({"vanData":result,
                        "msg":"success"}), 200
    
    except Exception as e:
        print(e)
        return jsonify({"msg":"something went wrong"}), 500


# jwt required 
@vans_routes_bp.route('/api/vans/<van_id>/host', methods = ["GET","PUT", "DELETE"])
@jwt_required()
def van_by_id_host(van_id):
    method = request.method
    logged_in_host_id = get_jwt_identity()
    van = van_collection.find_one({
            "_id":ObjectId(van_id),
            "hostId":logged_in_host_id
    })
    if not van:
            return jsonify({"error":"van not found"}),404
    
    if van["hostId"]!= logged_in_host_id:
                return jsonify({"error":"host does not have access to this van"}), 403

    if method == "GET":
        try:
            van["_id"] = str(van["_id"])
            return jsonify({"van": van}), 200
        except Exception as e:
            print(e)
            return jsonify({"error":"error fetching van by id by host"}), 500
    elif method == "PUT":
        try:
            data_to_update, problem = read_van(request.get_json(silent=True))
            if problem or not data_to_update:
                return jsonify({"error":problem or "nothing to update"}), 400

            van_collection.update_one({
                "_id":ObjectId(van_id),
                "hostId":logged_in_host_id
            }, {
                "$set": data_to_update
            } )

            return jsonify({"data":"success"}), 200
        except Exception as e:
             print(e)
             return jsonify({"error":"error updating this van"}), 500
        
    elif method == "DELETE":
        try:
            if on_a_trip(van_id):
                return jsonify({"error":"someone is using this van right now", "code":"on_a_trip"}), 409
            reason = (request.get_json(silent=True) or {}).get("reason")
            if reason not in REMOVE_REASONS and affects_others(van_id):
                return jsonify({"error":"travelers booked this van, so a reason is needed", "code":"reason_needed"}), 400

            van_collection.delete_one(
                { "_id":ObjectId(van_id),
                "hostId":logged_in_host_id})
            told = clear_van(van, reason)
            return jsonify({"delete_status":"success", "told":told}), 200
            
        except Exception as e:
            print(e)
            return jsonify({"error":"error deleting a van"}), 500


# jwt required 
# create a new van 
@vans_routes_bp.route('/api/vans/van/host', methods=["POST"])
@jwt_required()
def create_van_by_host():
    host_id = get_jwt_identity()
    try:
        host = user_collection.find_one({"_id":ObjectId(host_id)})
        if not host or not host.get("isHost"):
            return jsonify({"error":"only hosts can list a van"}), 403

        data, problem = read_van(request.get_json(silent=True))
        if not problem:
            missing = [key for key in VAN_FIELDS if key not in data]
            problem = "missing: " + ", ".join(missing) if missing else None
        if problem:
            return jsonify({"error":problem}), 400

        data["hostId"] = host_id
        res = van_collection.insert_one(data)
        data["_id"] = str(res.inserted_id)
        return jsonify({"van":data}), 200

    except Exception as e:
        print("error: ", e)
        return jsonify({"error":"error creating a new van by host"}), 500
 











