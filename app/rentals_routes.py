from flask import Blueprint,Flask, request, jsonify
from flask_cors import CORS
from .database import get_db
from bson import ObjectId
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask_jwt_extended import create_access_token,get_jwt,get_jwt_identity,jwt_required,JWTManager

db = get_db()

rental_routes_bp = Blueprint("rental_routes",__name__)
CORS(rental_routes_bp)
rentals_collection = db["rentals"]
vans_collection = db["vans"]

def parse_day(text):
    # "2027-01-04" as midnight, the way rentals are stored
    return datetime.strptime(text, "%Y-%m-%d")

def overlapping(van_id, first, last):
    # rentals of this van that share at least one day with first..last, both ends included
    return {"van_id":van_id,
            "start_date":{"$lte":last},
            "end_date":{"$gte":first}}

def dates_taken():
    return jsonify({"error":"this van is already booked for some of those dates"}), 409

@rental_routes_bp.route("/api/rentals", methods=["POST"])
@jwt_required()
def create_new_rental():
    user_id = get_jwt_identity()

    try:
        data = request.get_json()
        van_id = data["van_id"]
        start_date_obj = parse_day(data["startDate"])
        end_date_obj = parse_day(data["endDate"])
        van_object_id = ObjectId(van_id)
    except Exception as e:
        print(e)
        return jsonify({"error":"a van, a first day and a last day are required"}), 400

    today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    if end_date_obj < start_date_obj or start_date_obj < today:
        return jsonify({"error":"those dates can't be booked"}), 400

    try:
        if not vans_collection.find_one({"_id":van_object_id}):
            return jsonify({"error":"van not found"}), 404

        taken = overlapping(van_id, start_date_obj, end_date_obj)
        if rentals_collection.find_one(taken):
            return dates_taken()

        doc = {
            "van_id":van_id,
            "user_id":user_id,
            "start_date":start_date_obj,
            "end_date":end_date_obj,
            "created_at":datetime.now(ZoneInfo("America/New_York"))
        }
        new_id = rentals_collection.insert_one(doc).inserted_id

        # Two people can pass the check above at the same moment. Looking again after
        # saving means at least one of them sees the other and steps back.
        if rentals_collection.find_one({**taken, "_id":{"$ne":new_id}}):
            rentals_collection.delete_one({"_id":new_id})
            return dates_taken()

        return jsonify({
            "msg":"rental booked!",
            "success":"true"}), 200

    except Exception as e:
        print(e)
        return jsonify({"error":"error creating a new rental"}), 500


# days a van is taken, for the calendar. open to everyone, so it never says who booked
@rental_routes_bp.route("/api/vans/<van_id>/booked_dates", methods=["GET"])
def get_booked_dates(van_id):
    try:
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        rentals = rentals_collection.find({"van_id":van_id, "end_date":{"$gte":today}})
        booked_dates = [{
            "start_date":rental["start_date"].strftime("%Y-%m-%d"),
            "end_date":rental["end_date"].strftime("%Y-%m-%d")
        } for rental in rentals]
        return jsonify({"success":"true", "booked_dates":booked_dates}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error retrieving booked dates"}), 500


# cancel a trip that hasn't started. deleting it is what frees its dates for others
@rental_routes_bp.route("/api/rentals/<rental_id>", methods=["DELETE"])
@jwt_required()
def cancel_rental(rental_id):
    user_id = get_jwt_identity()
    if not ObjectId.is_valid(rental_id):
        return jsonify({"error":"booking not found"}), 404

    # The clock here is GMT. Where it's still the evening before, up to 12 hours
    # behind, the trip hasn't started yet.
    already_here = datetime.utcnow() - timedelta(hours=12)
    mine = {"_id":ObjectId(rental_id), "user_id":user_id}
    try:
        if rentals_collection.find_one_and_delete({**mine, "start_date":{"$gt":already_here}}):
            return jsonify({"success":"true", "msg":"trip canceled"}), 200
        if rentals_collection.find_one(mine):
            return jsonify({"error":"this trip has already started"}), 409
        return jsonify({"error":"booking not found"}), 404
    except Exception as e:
        print(e)
        return jsonify({"error":"error canceling the trip"}), 500


# get upcoming rentals by user, including any trip they are on now
@rental_routes_bp.route("/api/rentals/upcoming_rentals", methods=["GET"])
@jwt_required()
def get_upcoming_rentals():
    user_id = get_jwt_identity()
    try:
        today = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
        all_rentals_by_users = rentals_collection.find({"user_id":user_id,
                                                        "end_date":{"$gte":today}})
        
        upcoming_rentals_list = []

        for rental in all_rentals_by_users:
            rental["_id"] = str(rental["_id"])
            upcoming_rentals_list.append(rental)
    
        return jsonify({'success':'true',
                        "upcoming_rentals_list":upcoming_rentals_list}), 200
    except Exception as e:
        print(e)
        
        return jsonify({"error":"an error occurred when retreiving upcoming rentals"}), 500

@rental_routes_bp.route("/api/rentals/rental_history",methods=["GET"])
@jwt_required()
def get_rental_history():
    user_id = get_jwt_identity()
    try:
        rentals = rentals_collection.find({"user_id":user_id,
                                 "end_date":{"$lte":datetime.now()}})
        rental_history_list = []
        for rental in rentals:
            rental["_id"] = str(rental["_id"])
            rental_history_list.append(rental)
        
        return jsonify({"success":"true",
                        "rental history list":rental_history_list}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"an error occured retrieving rentals history"}), 500
