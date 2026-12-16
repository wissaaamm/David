<?php

require '/workspace/vendor/autoload.php';

use Illuminate\Database\Capsule\Manager as Capsule;
use Illuminate\Database\Eloquent\Model;
use Illuminate\Database\QueryException;

class ParentRecord extends Model
{
    protected $table = 'parents';

    public function integrations()
    {
        return $this->morphMany(Integration::class, 'owner');
    }

    public function events()
    {
        return $this->morphMany(OwnerEvent::class, 'owner');
    }
}

class Integration extends Model {}
class OwnerEvent extends Model {}

$capsule = new Capsule();
$capsule->addConnection([
    'driver' => 'pgsql',
    'host' => getenv('DB_HOST'),
    'database' => getenv('DB_DATABASE'),
    'username' => getenv('DB_USERNAME'),
    'password' => '',
    'charset' => 'utf8',
]);
$capsule->bootEloquent();
$db = $capsule->getConnection();
$db->statement('CREATE TABLE parents (id integer PRIMARY KEY)');
$db->statement('INSERT INTO parents VALUES (1), (2)');
foreach (['integrations' => 'varchar(64)', 'owner_events' => 'integer'] as $table => $type) {
    $db->statement("CREATE TABLE $table (id integer PRIMARY KEY, owner_type varchar(64), owner_id $type)");
    $db->statement("INSERT INTO $table VALUES (10, 'ParentRecord', '1'), (11, 'Other', '1'), (12, 'ParentRecord', '2')");
}

$db->enableQueryLog();
$output = [
    'php' => PHP_VERSION,
    'laravel' => Illuminate\Foundation\Application::VERSION,
    'postgres' => $db->selectOne('SHOW server_version')->server_version,
];
foreach (['integrations' => 'varchar', 'events' => 'integer'] as $relation => $type) {
    foreach (['direct', 'eager'] as $mode) {
        $db->flushQueryLog();
        try {
            $rows = $mode === 'direct'
                ? ParentRecord::findOrFail(1)->$relation()->get()
                : ParentRecord::with($relation)->findOrFail(1)->$relation;
            $queries = $db->getQueryLog();
            $last = end($queries);
            $result = ['ids' => $rows->modelKeys(), 'sql' => $last['query'], 'bindings' => $last['bindings']];
        } catch (QueryException $e) {
            $result = ['state' => $e->getCode(), 'error' => $e->getPrevious()->getMessage(),
                       'sql' => $e->getSql(), 'bindings' => $e->getBindings()];
        }
        $output["$type.$mode"] = $result;
    }
}
echo json_encode($output, JSON_PRETTY_PRINT | JSON_THROW_ON_ERROR), PHP_EOL;
