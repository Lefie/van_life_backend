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
users_collection = db["users"]
# travelers' requests: status is pending, accepted, declined or closed
requests_collection = db["requests"]
# the updates in someone's inbox. kind says what happened, the app puts it into words
notices_collection = db["notices"]

LONGEST_NOTE = 500
CANCEL_REASONS = ("repairs", "dates", "other")
REMOVE_REASONS = ("repairs", "sold", "break")

def parse_day(text):
    # "2027-01-04" as midnight, the way rentals are stored
    return datetime.strptime(text, "%Y-%m-%d")

def day_text(day):
    return day.strftime("%Y-%m-%d")

def earliest_today():
    # The clock here is GMT. This is today's date where it's still the day before,
    # so nobody is told that their today has already passed.
    return (datetime.utcnow() - timedelta(hours=12)).replace(hour=0, minute=0, second=0, microsecond=0)

def overlapping(van_id, first, last):
    # rentals of this van that share at least one day with first..last, both ends included
    return {"van_id":van_id,
            "start_date":{"$lte":last},
            "end_date":{"$gte":first}}

def dates_taken():
    return jsonify({"error":"this van is already booked for some of those dates"}), 409

def save_rental(van, user_id, first, last, price):
    # books the van and returns True, or returns False when some of the days are taken
    van_id = str(van["_id"])
    taken = overlapping(van_id, first, last)
    if rentals_collection.find_one(taken):
        return False

    doc = {
        "van_id":van_id,
        "user_id":user_id,
        "start_date":first,
        "end_date":last,
        # kept with the trip, so changing or removing the van later doesn't rewrite it
        "price":price,
        "van_name":van.get("name"),
        "host_id":van.get("hostId"),
        "created_at":datetime.now(ZoneInfo("America/New_York"))
    }
    new_id = rentals_collection.insert_one(doc).inserted_id

    # Two people can pass the check above at the same moment. Looking again after
    # saving means at least one of them sees the other and steps back.
    if rentals_collection.find_one({**taken, "_id":{"$ne":new_id}}):
        rentals_collection.delete_one({"_id":new_id})
        return False
    return True


def names_of(user_ids):
    # {user id: name} and nothing else about them
    ids = [ObjectId(user_id) for user_id in set(user_ids) if user_id and ObjectId.is_valid(user_id)]
    return {str(user["_id"]):user.get("name")
            for user in users_collection.find({"_id":{"$in":ids}}, {"name":1})}


def find_van(van_id):
    return vans_collection.find_one({"_id":ObjectId(van_id)}) if ObjectId.is_valid(van_id) else None


def total_of(trip, van=None):
    # a trip booked before prices were stored uses the van's price today
    price = trip.get("price")
    if price is None:
        price = (van or {}).get("price") or 0
    return int(price) * ((trip["end_date"] - trip["start_date"]).days + 1)


def notify(user_id, kind, trip, who_id, reason=None, van=None):
    # leaves an update in someone's inbox. trip is a rental or a request
    if not user_id:
        return
    van = van or find_van(trip["van_id"]) or {}
    notices_collection.insert_one({
        "user_id":user_id,
        "kind":kind,
        "van_name":van.get("name") or trip.get("van_name"),
        "image":van.get("imageUrl"),
        "start_date":trip["start_date"],
        "end_date":trip["end_date"],
        "total":total_of(trip, van),
        "who":names_of([who_id]).get(who_id),
        "reason":reason,
        "read":False,
        "created_at":datetime.utcnow()
    })


def close_overlapping(van_id, first, last):
    # Those days are booked now, so everyone else who asked for any of them is told.
    # Returns the ids of the travelers.
    told = []
    waiting = {**overlapping(van_id, first, last), "status":"pending"}
    while True:
        asked = requests_collection.find_one_and_update(waiting, {"$set":{"status":"closed"}})
        if not asked:
            return told
        notify(asked["user_id"], "taken", asked, asked["host_id"])
        told.append(asked["user_id"])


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

    if end_date_obj < start_date_obj or start_date_obj < earliest_today():
        return jsonify({"error":"those dates can't be booked"}), 400

    try:
        van = vans_collection.find_one({"_id":van_object_id})
        if not van:
            return jsonify({"error":"van not found"}), 404

        if not save_rental(van, user_id, start_date_obj, end_date_obj, van.get("price")):
            return dates_taken()
        close_overlapping(van_id, start_date_obj, end_date_obj)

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
        rentals = rentals_collection.find({"van_id":van_id, "end_date":{"$gte":earliest_today()}})
        booked_dates = [{
            "start_date":day_text(rental["start_date"]),
            "end_date":day_text(rental["end_date"])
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
        gone = rentals_collection.find_one_and_delete({**mine, "start_date":{"$gt":already_here}})
        if gone:
            van = find_van(gone["van_id"])
            notify(gone.get("host_id") or (van or {}).get("hostId"), "trip_canceled", gone, user_id, van=van)
            return jsonify({"success":"true", "msg":"trip canceled"}), 200
        if rentals_collection.find_one(mine):
            return jsonify({"error":"this trip has already started"}), 409
        return jsonify({"error":"booking not found"}), 404
    except Exception as e:
        print(e)
        return jsonify({"error":"error canceling the trip"}), 500


# the host calls off a trip in one of their vans before it starts: {"reason": "repairs"}
@rental_routes_bp.route("/api/rentals/<rental_id>/host_cancel", methods=["POST"])
@jwt_required()
def host_cancel_rental(rental_id):
    host_id = get_jwt_identity()
    reason = (request.get_json(silent=True) or {}).get("reason")
    if reason not in CANCEL_REASONS:
        return jsonify({"error":"reason has to be one of: " + ", ".join(CANCEL_REASONS)}), 400
    if not ObjectId.is_valid(rental_id):
        return jsonify({"error":"booking not found"}), 404
    try:
        rental = rentals_collection.find_one({"_id":ObjectId(rental_id)})
        van = rental and find_van(rental["van_id"])
        if not rental or host_id != ((van or {}).get("hostId") or rental.get("host_id")):
            return jsonify({"error":"booking not found"}), 404

        already_here = datetime.utcnow() - timedelta(hours=12)
        gone = rentals_collection.find_one_and_delete({"_id":rental["_id"], "start_date":{"$gt":already_here}})
        if not gone:
            return jsonify({"error":"this trip has already started"}), 409
        notify(gone["user_id"], "host_canceled", gone, host_id, reason=reason, van=van)
        return jsonify({"success":"true"}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error canceling the trip"}), 500


def on_a_trip(van_id):
    # someone has this van right now
    return rentals_collection.find_one({
        "van_id":van_id,
        "start_date":{"$lte":datetime.utcnow() - timedelta(hours=12)},
        "end_date":{"$gte":earliest_today()}}) is not None


def affects_others(van_id):
    # are there trips or requests that removing this van would cancel?
    return bool(rentals_collection.find_one({"van_id":van_id, "end_date":{"$gte":earliest_today()}})
                or requests_collection.find_one({"van_id":van_id, "status":"pending"}))


def clear_van(van, reason):
    # Call this once a van is no longer listed. Finished trips keep what they need to
    # still make sense, coming trips and requests are canceled, and everyone is told.
    # Returns the travelers' names.
    van_id, host_id = str(van["_id"]), van.get("hostId")
    for key, value in (("van_name", van.get("name")), ("host_id", host_id), ("price", van.get("price"))):
        rentals_collection.update_many({"van_id":van_id, key:{"$exists":False}}, {"$set":{key:value}})

    told = []
    while True:
        gone = rentals_collection.find_one_and_delete({"van_id":van_id, "end_date":{"$gte":earliest_today()}})
        if not gone:
            break
        notify(gone["user_id"], "van_removed", gone, host_id, reason=reason, van=van)
        told.append(gone["user_id"])
    while True:
        asked = requests_collection.find_one_and_update({"van_id":van_id, "status":"pending"}, {"$set":{"status":"closed"}})
        if not asked:
            break
        notify(asked["user_id"], "request_removed", asked, host_id, reason=reason, van=van)
        told.append(asked["user_id"])
    return sorted(set(filter(None, names_of(told).values())))


# every trip in the logged in host's vans, past and future, and who is on it
@rental_routes_bp.route("/api/rentals/host", methods=["GET"])
@jwt_required()
def get_host_rentals():
    host_id = get_jwt_identity()
    try:
        vans = {str(van["_id"]):van for van in vans_collection.find({"hostId":host_id})}
        rentals = list(rentals_collection.find({"$or":[
            {"van_id":{"$in":list(vans)}},
            {"host_id":host_id}]}).sort("start_date", 1))
        names = names_of([rental["user_id"] for rental in rentals])

        result = []
        for rental in rentals:
            van = vans.get(rental["van_id"], {})
            # trips booked before prices were stored use the van's price today
            price = rental.get("price")
            result.append({
                "_id":str(rental["_id"]),
                "van_id":rental["van_id"],
                "van_name":van.get("name") or rental.get("van_name"),
                "traveler":names.get(rental["user_id"]),
                "price":van.get("price") if price is None else price,
                "start_date":day_text(rental["start_date"]),
                "end_date":day_text(rental["end_date"])
            })
        return jsonify({"success":"true", "rentals":result}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error retrieving the trips in your vans"}), 500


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


# ---- requests: a traveler asks for a van, its host answers ----

def show_request(asked, van, name):
    return {
        "_id":str(asked["_id"]),
        "van_id":asked["van_id"],
        "van_name":(van or {}).get("name") or asked.get("van_name"),
        "image":(van or {}).get("imageUrl"),
        "price":asked.get("price"),
        "total":total_of(asked),
        "start_date":day_text(asked["start_date"]),
        "end_date":day_text(asked["end_date"]),
        "note":asked.get("note"),
        "who":name,
        "created_at":asked["created_at"].isoformat() + "Z"
    }


def close_unanswered(whose):
    # a request can't be accepted once its first day has passed, so the traveler hears about it
    late = {**whose, "status":"pending", "start_date":{"$lt":earliest_today()}}
    while True:
        asked = requests_collection.find_one_and_update(late, {"$set":{"status":"closed"}})
        if not asked:
            return
        notify(asked["user_id"], "unanswered", asked, asked["host_id"])


@rental_routes_bp.route("/api/requests", methods=["POST"])
@jwt_required()
def create_request():
    user_id = get_jwt_identity()
    try:
        data = request.get_json()
        van_id = data["van_id"]
        first = parse_day(data["startDate"])
        last = parse_day(data["endDate"])
        note = (data.get("note") or "").strip()
        ObjectId(van_id)
    except Exception as e:
        print(e)
        return jsonify({"error":"a van, a first day and a last day are required"}), 400

    if last < first or first < earliest_today():
        return jsonify({"error":"those dates can't be booked"}), 400
    if len(note) > LONGEST_NOTE:
        return jsonify({"error":"that note is too long"}), 400

    try:
        van = find_van(van_id)
        if not van:
            return jsonify({"error":"van not found"}), 404
        if van.get("hostId") == user_id:
            return jsonify({"error":"this is your own van"}), 403

        same_days = overlapping(van_id, first, last)
        if rentals_collection.find_one(same_days):
            return dates_taken()
        if requests_collection.find_one({**same_days, "user_id":user_id, "status":"pending"}):
            return jsonify({"error":"you already asked for some of those dates", "code":"already_asked"}), 409

        requests_collection.insert_one({
            "van_id":van_id,
            "van_name":van.get("name"),
            "host_id":van.get("hostId"),
            "user_id":user_id,
            "start_date":first,
            "end_date":last,
            # the price the traveler saw is the price they pay
            "price":van.get("price"),
            "note":note,
            "status":"pending",
            "created_at":datetime.utcnow()
        })
        return jsonify({"success":"true"}), 201
    except Exception as e:
        print(e)
        return jsonify({"error":"error sending the request"}), 500


# the traveler's own requests that are waiting for an answer
@rental_routes_bp.route("/api/requests/mine", methods=["GET"])
@jwt_required()
def get_my_requests():
    user_id = get_jwt_identity()
    try:
        close_unanswered({"user_id":user_id})
        waiting = list(requests_collection.find({"user_id":user_id, "status":"pending"}).sort("start_date", 1))
        hosts = names_of([asked["host_id"] for asked in waiting])
        return jsonify({"success":"true", "requests":[
            show_request(asked, find_van(asked["van_id"]), hosts.get(asked["host_id"])) for asked in waiting]}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error retrieving your requests"}), 500


# the traveler takes a request back
@rental_routes_bp.route("/api/requests/<request_id>", methods=["DELETE"])
@jwt_required()
def cancel_request(request_id):
    user_id = get_jwt_identity()
    if not ObjectId.is_valid(request_id):
        return jsonify({"error":"request not found"}), 404
    try:
        mine = {"_id":ObjectId(request_id), "user_id":user_id}
        asked = requests_collection.find_one_and_update({**mine, "status":"pending"}, {"$set":{"status":"closed"}})
        if asked:
            notify(asked["host_id"], "request_withdrawn", asked, user_id)
            return jsonify({"success":"true"}), 200
        if requests_collection.find_one(mine):
            return jsonify({"error":"this request was already answered"}), 409
        return jsonify({"error":"request not found"}), 404
    except Exception as e:
        print(e)
        return jsonify({"error":"error canceling the request"}), 500


# the host says yes or no: {"accept": true} or {"accept": false}
@rental_routes_bp.route("/api/requests/<request_id>/answer", methods=["POST"])
@jwt_required()
def answer_request(request_id):
    host_id = get_jwt_identity()
    accept = (request.get_json(silent=True) or {}).get("accept")
    if not isinstance(accept, bool):
        return jsonify({"error":"accept has to be true or false"}), 400
    if not ObjectId.is_valid(request_id):
        return jsonify({"error":"request not found"}), 404

    this_one = {"_id":ObjectId(request_id), "host_id":host_id}
    try:
        close_unanswered({"host_id":host_id})
        # only one answer can claim it, however many times the button is pressed
        asked = requests_collection.find_one_and_update(
            {**this_one, "status":"pending"},
            {"$set":{"status":"accepted" if accept else "declined"}})
        if not asked:
            if requests_collection.find_one(this_one):
                return jsonify({"error":"this request is no longer waiting"}), 409
            return jsonify({"error":"request not found"}), 404
    except Exception as e:
        print(e)
        return jsonify({"error":"error answering the request"}), 500

    if not accept:
        notify(asked["user_id"], "declined", asked, host_id)
        return jsonify({"success":"true", "told":[]}), 200

    try:
        van = find_van(asked["van_id"])
        booked = van and save_rental(van, asked["user_id"], asked["start_date"], asked["end_date"], asked.get("price"))
    except Exception as e:
        print(e)
        requests_collection.update_one({"_id":asked["_id"]}, {"$set":{"status":"pending"}})
        return jsonify({"error":"error booking the trip"}), 500

    if not booked and van and not rentals_collection.find_one(
            overlapping(asked["van_id"], asked["start_date"], asked["end_date"])):
        # two answers at the same moment both stepped back, so the days are still free
        requests_collection.update_one({"_id":asked["_id"]}, {"$set":{"status":"pending"}})
        return jsonify({"error":"that didn't go through, try again"}), 503

    if not booked:
        requests_collection.update_one({"_id":asked["_id"]}, {"$set":{"status":"closed"}})
        notify(asked["user_id"], "taken", asked, host_id)
        return dates_taken()

    notify(asked["user_id"], "accepted", asked, host_id, van=van)
    told = close_overlapping(asked["van_id"], asked["start_date"], asked["end_date"])
    return jsonify({"success":"true", "told":sorted(set(filter(None, names_of(told).values())))}), 200


# ---- inbox: requests to answer, and updates ----

@rental_routes_bp.route("/api/inbox", methods=["GET"])
@jwt_required()
def get_inbox():
    user_id = get_jwt_identity()
    try:
        close_unanswered({"host_id":user_id})
        waiting = list(requests_collection.find({"host_id":user_id, "status":"pending"}).sort("created_at", 1))
        names = names_of([asked["user_id"] for asked in waiting])
        requests = []
        for asked in waiting:
            shown = show_request(asked, find_van(asked["van_id"]), names.get(asked["user_id"]))
            shown["finished_trips"] = rentals_collection.count_documents(
                {"user_id":asked["user_id"], "end_date":{"$lt":earliest_today()}})
            requests.append(shown)

        updates = [{
            "_id":str(notice["_id"]),
            "kind":notice["kind"],
            "van_name":notice.get("van_name"),
            "image":notice.get("image"),
            "start_date":day_text(notice["start_date"]),
            "end_date":day_text(notice["end_date"]),
            "total":notice.get("total"),
            "who":notice.get("who"),
            "reason":notice.get("reason"),
            "read":notice.get("read", False),
            "created_at":notice["created_at"].isoformat() + "Z"
        } for notice in notices_collection.find({"user_id":user_id}).sort("created_at", -1)]
        return jsonify({"success":"true", "requests":requests, "updates":updates}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error retrieving the inbox"}), 500


# the number in the menu: requests to answer plus updates not seen yet
@rental_routes_bp.route("/api/inbox/count", methods=["GET"])
@jwt_required()
def get_inbox_count():
    user_id = get_jwt_identity()
    try:
        for whose in ("host_id", "user_id"):
            close_unanswered({whose:user_id})
        waiting = requests_collection.count_documents({"host_id":user_id, "status":"pending"})
        unread = notices_collection.count_documents({"user_id":user_id, "read":False})
        return jsonify({"success":"true", "count":waiting + unread}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error counting the inbox"}), 500


@rental_routes_bp.route("/api/inbox/read", methods=["POST"])
@jwt_required()
def read_inbox():
    try:
        notices_collection.update_many({"user_id":get_jwt_identity(), "read":False}, {"$set":{"read":True}})
        return jsonify({"success":"true"}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error updating the inbox"}), 500


# closes one update for good
@rental_routes_bp.route("/api/inbox/<notice_id>", methods=["DELETE"])
@jwt_required()
def close_update(notice_id):
    if not ObjectId.is_valid(notice_id):
        return jsonify({"error":"update not found"}), 404
    try:
        gone = notices_collection.delete_one({"_id":ObjectId(notice_id), "user_id":get_jwt_identity()})
        if gone.deleted_count == 0:
            return jsonify({"error":"update not found"}), 404
        return jsonify({"success":"true"}), 200
    except Exception as e:
        print(e)
        return jsonify({"error":"error closing the update"}), 500
